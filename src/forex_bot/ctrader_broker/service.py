"""Broker service assembly — real components, ownership, event loop, teardown.

This is the ONLY module (besides the type-level composition in
session_owner) that touches the adapter stack directly. Every other module
in the package — client, protocol, config, errors, ipc, ownership — has no
direct-connect path (enforced by tests/unit/ctrader_broker/test_failclosed.py).

Exit contract (mirrors deploy/systemd/ayumi-ctrader-broker.service):
    0  clean stop (SIGTERM)
    2  human-required — ownership conflict, auth/system halt, credential
       failure (``RestartPreventExitStatus=2`` keeps the unit down; page a
       human, never a restart loop)
    3  internal IPC/startup failure — supervisor restarts
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from adapters.ctrader.account_state import get_open_positions, get_pending_orders
from adapters.ctrader.connection_manager import ConnectionManager
from adapters.ctrader.credential_store import CredentialStore, Credentials
from adapters.ctrader.lot_size_evidence import validate_lot_interpretation
from adapters.ctrader.reconnect_strategy import ReconnectStrategy
from adapters.ctrader.session import cTraderSession
from adapters.ctrader.token_lifecycle import TokenLifecycle
from ctrader_broker.config import (
    SYMBOL_ID_MAP_ENV,
    BrokerConfig,
    account_store_names,
    load_account_store,
    parse_symbol_id_map,
)
from ctrader_broker.errors import BrokerBadRequestError, BrokerError, BrokerNotConnectedError
from ctrader_broker.feed_hub import FeedHub
from ctrader_broker.session_feed import SessionFeedSource
from ctrader_broker.ipc import BrokerIPCServer
from ctrader_broker.ownership import SessionOwnership
from ctrader_broker.session_owner import BrokerSessionOwner

logger = logging.getLogger("ayumi.broker.service")

# Same timeout the order API uses for its catalog round-trips (broker_order_state.py).
_SYMBOLS_TIMEOUT_S = 15.0

# Card 48f9f9bf: periodic tick-receipt telemetry. One INFO line per interval
# (30s class, aligned with existing periodic health lines) so during outages
# "server stopped sending" (ticks=0 line still emitted) is distinguishable
# from "log line absent". Monitor/telemetry ONLY — zero change to any
# trading, evaluation, or order path.
_TICK_RECEIPT_LOG_INTERVAL_S = 30.0


class TickReceiptCounter:
    """Interval-based tick-receipt counter (card 48f9f9bf).

    Owns its own lock and NOTHING else: record() runs on the reactor thread
    (feed-source tick callback path), drain() runs on the broker loop thread.
    Locking order: this lock is a leaf — it never nests inside any feed or
    connection lock, so no deadlock is possible against the feed's internal
    locks. Counters RESET on drain so each interval line reports only that
    interval's traffic (delta semantics, never cumulative-since-start).
    """

    def __init__(self, expected_symbols: Any = ()) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._expected: set[str] = {
            str(s).strip().upper() for s in (expected_symbols or ()) if s
        }

    def record(self, symbol: Any) -> None:
        name = str(symbol).strip().upper() if symbol else "<unknown>"
        with self._lock:
            self._counts[name] = self._counts.get(name, 0) + 1

    def drain(self) -> dict:
        """Snapshot-and-reset one interval: total, per-symbol counts, stale list."""
        with self._lock:
            counts = dict(self._counts)
            self._counts = {}
        total = sum(counts.values())
        stale = sorted(self._expected - set(counts)) if self._expected else []
        return {
            "total": total,
            "per_symbol": dict(sorted(counts.items())),
            "stale": stale,
        }


def _wire_tick_receipt_counter(feed_source: Any) -> TickReceiptCounter | None:
    """Wrap the feed source's existing tick callback with a counting shim.

    SessionFeedSource exposes a single-callback slot (``_tick_cb``) already
    held by the session owner — the shim COMPOSES (count, then delegate) so
    the owner's IPC tick forwarding is untouched. Returns None (no telemetry,
    loop stays silent) when there is no live callback to wrap, so a silent
    line can never masquerade as a zero-tick interval.
    """
    if feed_source is None:
        return None
    inner_tick_cb = getattr(feed_source, "_tick_cb", None)
    if inner_tick_cb is None:
        return None
    expected = []
    subscribed = getattr(feed_source, "subscribed_symbol_names", None)
    if callable(subscribed):
        try:
            expected = list(subscribed())
        except Exception:  # noqa: BLE001 — telemetry must never break the feed
            expected = []
    if not expected:
        expected = list(getattr(feed_source, "_symbols", ()) or ())
    counter = TickReceiptCounter(expected)

    def _counting_tick_cb(tick: Any) -> None:
        try:
            symbol = tick.get("symbol") if isinstance(tick, dict) else None
            counter.record(symbol)
        except Exception:  # noqa: BLE001 — telemetry must never break the feed
            pass
        inner_tick_cb(tick)

    feed_source._tick_cb = _counting_tick_cb
    return counter


def _wire_tick_receipt_counters(feed_sources: Any) -> TickReceiptCounter | None:
    """Multi-account variant (merge of 48f9f9bf onto adeb77e3 multi-owner main).

    One SHARED counter wrapped around every binding feed source that has a
    live tick callback; returns None only when NO source had one (same
    loud-off contract as the single-source helper). Telemetry-only.
    """
    counter = TickReceiptCounter()
    wired = False
    for feed_source in feed_sources or ():
        if feed_source is None:
            continue
        inner_tick_cb = getattr(feed_source, "_tick_cb", None)
        if inner_tick_cb is None:
            continue
        wired = True
        subscribed = getattr(feed_source, "subscribed_symbol_names", None)
        if callable(subscribed):
            try:
                counter._expected.update(
                    str(sym).strip().upper()
                    for sym in subscribed() if sym
                )
            except Exception:  # noqa: BLE001 — telemetry must never break the feed
                pass
        counter._expected.update(
            str(sym).strip().upper()
            for sym in (getattr(feed_source, "_symbols", ()) or ()) if sym
        )

        def _counting_tick_cb(tick: Any, _inner=inner_tick_cb) -> None:
            try:
                symbol = tick.get("symbol") if isinstance(tick, dict) else None
                counter.record(symbol)
            except Exception:  # noqa: BLE001 — telemetry must never break the feed
                pass
            _inner(tick)

        feed_source._tick_cb = _counting_tick_cb
    return counter if wired else None


class Components:
    """Injected broker components (production build + test fakes)."""

    def __init__(
        self,
        *,
        credential_store: Any,
        token_lifecycle: Any,
        session_factory: Callable[[], Any],
        connection_manager: ConnectionManager | None = None,
        strategy: ReconnectStrategy | None = None,
        positions_fn: Callable[..., list] | None = None,
        account_id_hint: int | None = None,
        # CB2 (card d7776922):
        order_submit_fn: Callable[[Any, int, dict], dict] | None = None,
        app_auth_fn: Callable[[Any], dict] | None = None,
        feed_source: Any = None,
        # CB3-lite deploy-window wiring (ef9b7775 chain): fetch-trendbars
        # source on THE owned session. Same seam contract as positions_fn.
        trendbars_fn: Callable[..., list] | None = None,
        # Card 21f19906: deals-history source on THE owned session.
        # Same seam contract as trendbars_fn.
        deals_fn: Callable[..., list] | None = None,
        # Card a87d5bc6: pending-orders source on THE owned session —
        # same seam contract as positions_fn.
        orders_fn: Callable[..., list] | None = None,
        # Empty/unset → single-account composition, field-identical to the
        # pre-adeb77e3 broker (legacy keys unchanged; additive snapshot
        # keys only — rin r1 L1).
        extra_accounts: tuple["AccountBinding", ...] = (),
    ) -> None:
        self.credential_store = credential_store
        self.token_lifecycle = token_lifecycle
        self.session_factory = session_factory
        self.connection_manager = connection_manager
        self.strategy = strategy
        self.positions_fn = positions_fn
        self.account_id_hint = account_id_hint
        self.order_submit_fn = order_submit_fn
        self.app_auth_fn = app_auth_fn
        self.feed_source = feed_source
        self.trendbars_fn = trendbars_fn
        self.deals_fn = deals_fn
        self.orders_fn = orders_fn
        self.extra_accounts = tuple(extra_accounts)

    @property
    def account_bindings(self) -> tuple["AccountBinding", ...]:
        """PRIMARY binding (legacy fields) + extras, in registry order.

        ``store_name=None`` on the primary marks the canonical store (named
        "canonical store" in registry refusals and the shared-token
        warning).
        """
        hint = self.account_id_hint
        primary_id = int(hint) if hint is not None else int(
            getattr(self.credential_store.get(), "account_id", 0)
        )
        primary = AccountBinding(
            account_id=primary_id,
            role="primary",
            credential_store=self.credential_store,
            token_lifecycle=self.token_lifecycle,
            session_factory=self.session_factory,
            feed_source=self.feed_source,
            store_name=None,
        )
        return (primary, *self.extra_accounts)


def _parse_symbol_id_map(raw: str | None) -> dict[int, tuple[str, int]] | None:
    """Back-compat alias: the parser now lives in broker config (d193bdd0)."""
    return parse_symbol_id_map(raw)


def build_components(config: BrokerConfig) -> Components:
    """Production composition: canonical store → lifecycle → session."""
    store = CredentialStore(env_path=config.env_path)
    lifecycle = TokenLifecycle(store)
    account_id = store.get().account_id

    # Cards a1407a58 + d193bdd0: OPTIONAL config symbol map hook, bound
    # into get_open_positions (applied only after catalog + bounded retry
    # miss, loud-logged there). Behaviour choice (d193bdd0): the
    # BrokerConfig field wins; when it is unset (e.g. directly-constructed
    # BrokerConfig in tests/tools), the documented AYUMI_SYMBOL_ID_MAP env
    # FALLBACK still applies. Both absent = current behavior.
    symbol_id_map = (
        config.symbol_id_map
        if config.symbol_id_map is not None
        else _parse_symbol_id_map(os.environ.get(SYMBOL_ID_MAP_ENV))
    )
    # Card a4e4d30c: STARTUP-TIME lot-interpretation assertion. The
    # recorded catalog (fixtures, never a live query) proves names for
    # symbolIds 1/2/4 with lotSize OMITTED (unproven). Cross-check the
    # effective lot interpretation against that record: a config
    # override contradicting the recorded NAME, or a proven contract
    # size appearing from nowhere for an unproven id, fails the startup
    # CLOSED (LotSizeEvidenceError) rather than silently mis-scaling
    # live volume.
    validate_lot_interpretation(
        {},  # engine cache is cold at composition; unproven until fed
        symbol_id_map=symbol_id_map,
    )
    def positions_fn(session: Any, account_id: int, *, timeout: float):
        # Use the order API's warmed per-symbol cache: the same lotSize source
        # that multiplies lots on send is the divisor on the read boundary.
        # A Condition on the API's lock makes the exceptional cold fill
        # single-flight without adding a lock that could invert with it.
        order_api = session._get_order_api()
        with order_api._lock:
            lot_sizes = dict(order_api._symbol_lots)
            symbol_ids = dict(order_api._symbol_ids)
            # Keep the cold-fill guard on the order API, not in this call's
            # closure: pooled reconcile reads share one catalog fetch. A
            # catalog request populates all symbols, so one guard is
            # intentionally shared across symbol IDs as well.
            resolve_condition = getattr(
                order_api, "_positions_resolve_condition", None
            )
            if resolve_condition is None:
                resolve_condition = threading.Condition(order_api._lock)
                order_api._positions_resolve_condition = resolve_condition
                order_api._positions_resolving = False
                order_api._positions_resolve_attempted = set()
                order_api._positions_resolve_cache_snapshot = None
                order_api._positions_resolve_failure_generation = 0
            cache_snapshot = tuple(sorted(
                (str(key), int(value))
                for key, value in order_api._symbol_lots.items()
            ))
            previous_snapshot = order_api._positions_resolve_cache_snapshot
            if (
                previous_snapshot is not None
                and cache_snapshot != previous_snapshot
            ):
                # The order API owns this cache and clears/replaces it on
                # reconnect. Invalidate service-side negative knowledge when
                # its contents change, without touching broker_order_state.py.
                order_api._positions_resolve_attempted.clear()
            order_api._positions_resolve_cache_snapshot = cache_snapshot
        symbol_catalog = {
            int(symbol_id): (name, lot_sizes.get(int(symbol_id), 0))
            for name, symbol_id in symbol_ids.items()
        }
        def lookup(symbol_id: int) -> int:
            key = int(symbol_id)
            with resolve_condition:
                lot = order_api._symbol_lots.get(key)
                if lot:
                    return lot
                failure_generation = (
                    order_api._positions_resolve_failure_generation
                )
                while order_api._positions_resolving:
                    resolve_condition.wait()
                    lot = order_api._symbol_lots.get(key)
                    if lot:
                        return lot
                    if (
                        order_api._positions_resolve_failure_generation
                        != failure_generation
                    ):
                        return 0
                if key in order_api._positions_resolve_attempted:
                    return 0
                order_api._positions_resolving = True
                order_api._positions_resolve_attempted.add(key)
            try:
                order_api._ensure_symbol_lots(symbol_id=key)
            except Exception as exc:  # noqa: BLE001 - fail closed as UNKNOWN
                logger.warning(
                    "Position lot-size resolve failed for symbolId=%s: %s",
                    key,
                    exc,
                )
            finally:
                with resolve_condition:
                    order_api._positions_resolving = False
                    if not order_api._symbol_lots.get(key):
                        order_api._positions_resolve_attempted.discard(key)
                        order_api._positions_resolve_failure_generation += 1
                    order_api._positions_resolve_cache_snapshot = tuple(sorted(
                        (str(cache_key), int(cache_value))
                        for cache_key, cache_value
                        in order_api._symbol_lots.items()
                    ))
                    resolve_condition.notify_all()
            with order_api._lock:
                return int(order_api._symbol_lots.get(key, 0) or 0)
        kwargs = {
            "timeout": timeout,
            "lot_size_lookup": lookup,
            "symbol_catalog": symbol_catalog,
        }
        if symbol_id_map is not None:
            kwargs["symbol_id_map"] = symbol_id_map
        return get_open_positions(session, account_id, **kwargs)

    def orders_fn(session: Any, account_id: int, *, timeout: float):
        # Card a87d5bc6: SAME warmed per-symbol cache as positions_fn
        # (the order API's SymbolsList/SymbolById authority), read under
        # its lock as an immutable snapshot. NO cold-fill resolve here: a
        # cold cache degrades the row to the raw symbol id / null volume
        # — the orders read stays exactly ONE trader request on the wire,
        # never an extra SymbolsList round trip.
        order_api = session._get_order_api()
        with order_api._lock:
            lot_sizes = dict(order_api._symbol_lots)
            symbol_ids = dict(order_api._symbol_ids)
        symbol_catalog = {
            int(symbol_id): (name, lot_sizes.get(int(symbol_id), 0))
            for name, symbol_id in symbol_ids.items()
        }
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "symbol_catalog": symbol_catalog,
        }
        if symbol_id_map is not None:
            kwargs["symbol_id_map"] = symbol_id_map
        return get_pending_orders(session, account_id, **kwargs)

    def session_factory() -> cTraderSession:
        return cTraderSession(
            lifecycle,
            store,
            host=config.host,
            port=config.port,
        )

    components = Components(
        credential_store=store,
        token_lifecycle=lifecycle,
        session_factory=session_factory,
        positions_fn=positions_fn,
        orders_fn=orders_fn,
        account_id_hint=account_id,
        order_submit_fn=duck_order_submit,
        # CB3-lite: trendbars served from THE owned session (RULE #1) —
        # never a second transport (the standalone spot-feed adapter opens
        # its own TCP connection and is NOT safe here).
        trendbars_fn=session_trendbars_fn,
        # Card 21f19906: deals served from THE owned session — the same
        # RULE #1 single-session posture as trendbars_fn.
        deals_fn=session_deals_fn,
        # Card 49ede470: wire THE session's spot events into the feed hub —
        # this is the CB3 bar/tick fanout the startup log promised.
        feed_source=SessionFeedSource(
            list(config.feed_symbols), list(config.feed_timeframes)
        ),
        # Card adeb77e3: per-account stores → independent secondary bindings.
        extra_accounts=build_extra_accounts(config, primary_store=store),
    )
    # Card adeb77e3 rin r1 (M1): the shared-token WARNING is a boot decision
    # over the FULL binding set (primary + extras) at THE production call
    # shape — a canonical JSON store and an extra KV store carrying an
    # IDENTICAL access token (the most likely operator mistake) MUST log the
    # loud warning here (design decision 2). build_extra_accounts stays
    # construction-only.
    warn_shared_tokens(components.account_bindings, primary_store=store)
    return components


# ── Card adeb77e3: per-account registry (M1) ──────────────────────────────

#: Broker roles. PRIMARY keeps today's contracts bit-identical (permanent
#: halt = process exit 2, legacy IPC fields); SECONDARY halts are LOUD but
#: non-fatal (design decision 6).
ROLE_PRIMARY = "primary"
ROLE_SECONDARY = "secondary"


@dataclass(frozen=True)
class AccountBinding:
    """One account's independent composition inside the ONE broker process.

    Everything here is per-account instance state (design decision 3): own
    credential store, own TokenLifecycle, own session factory closure, own
    SessionFeedSource. ``store_name`` is None for the canonical primary.
    """

    account_id: int
    role: str
    credential_store: Any
    token_lifecycle: Any
    session_factory: Callable[[], Any]
    feed_source: Any
    store_name: str | None = None


class KeyValueCredentialStore:
    """KEY=value per-account credential store (duck-typed CredentialStore).

    Named obstacle (card adeb77e3, envelope design decision 2): the design
    text builds extras via ``CredentialStore(env_path, credentials_path=…)``,
    but CredentialManager parses ONLY the canonical JSON store while the
    actual per-account store on this host (``data/.credentials.ftmo``) is
    the KEY=value FTMO contract — ``CredentialStore`` would fail at boot
    with ``CredentialError: Failed to load credentials``. The adapter
    package is OUTSIDE this card's allowed_files, so the composition root
    builds THIS store for extra accounts instead. The CredentialStore
    contract is kept exactly: ``get()`` → frozen-style
    :class:`~adapters.ctrader.credential_store.Credentials`,
    ``update_tokens(access, refresh, expires_at)`` persists rotation
    atomically (tmp + rename, 0600), and no secret value is ever logged.

    Expiry: the KEY=value contract has NO expiry key (adding one would make
    ``scripts/ftmo_broker_validation.py::load_ftmo_credentials`` refuse the
    shared file as an unknown key), so ``expires_at`` stays None and
    TokenLifecycle treats the grant as fresh-until-known — the same
    assumption that loader documents.
    """

    ACCESS_KEY = "FTMO_CTRADER_ACCESS_TOKEN"
    REFRESH_KEY = "FTMO_CTRADER_REFRESH_TOKEN"

    def __init__(self, store_path: str | Path) -> None:
        self._path = Path(store_path)

    @property
    def store_path(self) -> Path:
        return self._path

    def get(self) -> Credentials:
        """Parse the store file fresh on every read (runtime truth — an
        external rotation must be visible without a broker restart)."""
        from ctrader_broker.config import parse_account_store_file

        entry = parse_account_store_file(self._path)
        return Credentials(
            client_id=entry.client_id,
            client_secret=entry.client_secret,
            access_token=entry.access_token,
            refresh_token=entry.refresh_token,
            account_id=entry.account_id,
            # Not on the KEY=value contract — mirror the account id rather
            # than fabricate a distinct login value.
            trader_login=entry.account_id,
            expires_at=None,
        )

    def update_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expires_at: Any = None,
    ) -> None:
        """Persist a token rotation to the KEY=value store (0600, atomic).

        Only the two known token lines are rewritten in place — comments,
        blank lines and key order are preserved. ``expires_at`` is accepted
        for contract parity and NOT persisted (no contract key exists; see
        the class docstring).
        """
        lines = self._path.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(self.ACCESS_KEY + "="):
                out.append(f"{self.ACCESS_KEY}={access_token}")
            elif stripped.startswith(self.REFRESH_KEY + "="):
                out.append(f"{self.REFRESH_KEY}={refresh_token}")
            else:
                out.append(line)
        tmp = self._path.with_name(self._path.name + ".broker-tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(out) + ("\n" if out else ""))
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(self._path))
        logger.info(
            "Token rotation persisted to KEY=value store %s (expires_at not "
            "carried by this store contract)",
            self._path,
        )


def build_extra_accounts(
    config: BrokerConfig,
    *,
    primary_store: Any,
) -> tuple[AccountBinding, ...]:
    """Build SECONDARY AccountBindings from ``AYUMI_CTRADER_ACCOUNT_STORES``.

    Construction-only: duplicate-account REFUSAL is a boot exit-2 decision
    and lives in :func:`validate_account_registry` (called by run_broker
    inside its BrokerError → exit-2 path). The shared-token WARNING is ALSO
    a boot decision — but over the FULL binding set (primary + extras), so
    it lives in the composition root :func:`build_components` (rin r1 M1:
    warning here over extras only was dead code for the primary↔extra
    case, the most likely operator mistake).

    Each extra store becomes an independent KeyValueCredentialStore +
    TokenLifecycle + session factory + SessionFeedSource (secondary feed
    defaults mirror config.feed_symbols/feed_timeframes — design decision
    3). No component is shared with the primary binding except the broker
    process, the supervisor loop, and the config object.
    """
    names = account_store_names()
    if not names:
        return ()
    entries = [load_account_store(config.root, name) for name in names]

    def extra_factory(entry_acc: Any, store_acc: Any) -> Callable[[], cTraderSession]:
        def factory() -> cTraderSession:
            return cTraderSession(
                entry_acc,
                store_acc,
                host=config.host,
                port=config.port,
            )
        return factory

    bindings: list[AccountBinding] = []
    for entry in entries:
        store = KeyValueCredentialStore(entry.path)
        lifecycle = TokenLifecycle(store)
        bindings.append(AccountBinding(
            account_id=entry.account_id,
            role=ROLE_SECONDARY,
            credential_store=store,
            token_lifecycle=lifecycle,
            session_factory=extra_factory(lifecycle, store),
            feed_source=SessionFeedSource(
                list(config.feed_symbols), list(config.feed_timeframes)
            ),
            store_name=entry.name,
        ))
    return tuple(bindings)


def validate_account_registry(bindings: tuple[AccountBinding, ...]) -> None:
    """Refuse duplicate account_ids across stores — LOUD, exit-2 grade.

    Same-account contention stays fail-closed (design decision 2): two
    configured stores carrying ONE account_id would fight over the cTrader
    per-account session (a second session silently evicts the first), so
    the broker refuses to boot naming the duplicated account and both
    stores. Raises :class:`BrokerError` (run_broker maps it to exit 2).
    """
    seen: dict[int, str] = {}
    for binding in bindings:
        origin = binding.store_name or "canonical store"
        prior = seen.get(binding.account_id)
        if prior is not None:
            raise BrokerError(
                f"duplicate account_id {binding.account_id} across credential "
                f"stores ({prior!r} and {origin!r}) — same-account cTrader "
                "session contention is fail-closed; remove the duplicate store "
                "from AYUMI_CTRADER_ACCOUNT_STORES (card adeb77e3)"
            )
        seen[binding.account_id] = origin


def warn_shared_tokens(
    bindings: tuple[AccountBinding, ...],
    *,
    primary_store: Any = None,
) -> None:
    """Boot WARNING when two stores carry an IDENTICAL access token.

    A shared OAuth grant means the next rotation by either account evicts
    the sibling session (design decision 2) — warn once, naming only the
    account ids and store names, NEVER token material.
    """

    def _token_of(binding: AccountBinding) -> str:
        if primary_store is not None and binding.store_name is None:
            try:
                return str(primary_store.get().access_token)
            except Exception:  # noqa: BLE001 — warning must never break boot
                return ""
        getter = getattr(binding.credential_store, "get", None)
        if not callable(getter):
            return ""
        try:
            return str(getter().access_token)
        except Exception:  # noqa: BLE001
            return ""

    entries: list[tuple[int, str, str]] = []
    for binding in bindings:
        origin = binding.store_name or "canonical store"
        entries.append((binding.account_id, origin, _token_of(binding)))
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            id_a, name_a, tok_a = entries[i]
            id_b, name_b, tok_b = entries[j]
            if tok_a and tok_a == tok_b:
                logger.warning(
                    "SHARED access token across accounts %d (%s) and %d (%s) "
                    "— one OAuth grant backs two sessions; the next rotation "
                    "by either account will evict the sibling (card adeb77e3 "
                    "design decision 2)",
                    id_a, name_a, id_b, name_b,
                )


def duck_order_submit(session: Any, account_id: int, params: dict) -> dict:
    """Production order routing on THE owned session (duck-typed).

    Uses whichever order API the adapter session exposes — NO risk
    evaluation happens here (RiskAuthority stays consumer-side pre-submit,
    CB2 ruling). Missing adapter capability fails LOUD (E_NOT_CONNECTED
    envelope) — never a fabricated ack.
    """
    action = str(params.get("action", "open"))
    # Card b761beaf A2: the order surface is MARKET + LIMIT. LIMIT requires
    # a positive price (forwarded to the session fn); anything else fails
    # as a request-shape error (E_BAD_REQUEST) — never silently downgraded
    # to a market order.
    otype = str(params.get("type", "market")).strip().lower()
    if action == "open" and otype not in ("market", "limit"):
        raise BrokerBadRequestError(
            f"send-order type must be 'market' or 'limit', got {otype!r}"
        )
    if action == "open" and otype == "limit":
        price = params.get("price")
        if not isinstance(price, (int, float)) or isinstance(price, bool) \
                or float(price) <= 0:
            raise BrokerBadRequestError(
                "limit order requires a positive numeric 'price'"
            )
    for name in ("send_order", "new_order", "submit_order"):
        fn = getattr(session, name, None)
        if not callable(fn):
            continue
        if action == "close":
            closer = getattr(session, "close_position", None)
            if not callable(closer):
                break
            # Card 0b27abc1: close requires an EXPLICIT positive volume —
            # the silent 0.01 partial-close default is dead. Missing,
            # non-numeric, or <= 0 volume is a REQUEST-SHAPE error
            # (E_BAD_REQUEST), never a silently shrunk position.
            vol = params.get("volume_lots")
            if isinstance(vol, bool) or not isinstance(vol, (int, float)) \
                    or float(vol) <= 0:
                raise BrokerBadRequestError(
                    "close requires explicit positive volume_lots"
                )
            # Card 0b27abc1 r3: forward the position's symbol when the
            # caller supplied one — the session close then uses the
            # per-symbol wire lot size (10^5 FX, 100 XAUUSD) and the
            # relay-scale-tolerant (WARNING, not raise) full-close guard.
            close_kwargs: dict[str, Any] = {}
            if params.get("symbol"):
                close_kwargs["symbol"] = str(params["symbol"])
            # Card af0b0301: forward the caller's stable intent id — the
            # broker-side registry dedupes close retries (a same-id retry
            # NEVER routes a second ProtoOAClosePositionReq; it returns the
            # awaited/recorded verdict).
            intent_id = params.get("intent_id")
            if intent_id is not None:
                intent_id = str(intent_id).strip()
                if not intent_id or len(intent_id) > 128:
                    raise BrokerBadRequestError(
                        "close intent_id must be a non-empty string of at "
                        "most 128 characters"
                    )
                close_kwargs["intent_id"] = intent_id
            result = closer(
                int(params["position_id"]),
                float(params["volume_lots"]),
                **close_kwargs,
            )
            if isinstance(result, dict):
                # Card 0b27abc1: accepted comes from the resolved verdict
                # dict's own field — never truthy-dict (a rejected-close
                # dict is truthy as a mapping).
                accepted = bool(result.get("accepted"))
                status = str(result.get("status")
                             or ("submitted" if accepted else "submit_failed"))
                # Card 0b27abc1 r3: forward the verdict's reason into the
                # envelope — a rejected close's errorCode+description must
                # reach the ops caller (None-safe: absent key → None).
                reason = result.get("reason")
            else:
                accepted = bool(result)
                status = "submitted" if accepted else "submit_failed"
                reason = None
            return {
                "order_id": f"close-{params['position_id']}-{__import__('uuid').uuid4().hex[:8]}",
                "status": status,
                "action": "close",
                "position_id": int(params["position_id"]),
                "accepted": accepted,
                "reason": reason,
            }
        # Card b9f08e6f SL/TP ruling (owner): naked orders are NOT
        # acceptable at any tier — forward inline sl/tp to the routed
        # order. A session that cannot carry them fails loud (TypeError
        # surfaces — never silently stripped into a naked order).
        kwargs: dict[str, Any] = {
            "comment": str(params.get("comment", "broker-cb2")),
        }
        route_order = params.get("_route_order")
        if route_order is not None:
            kwargs["on_order_id"] = route_order
        if otype == "limit":
            kwargs["price"] = float(params["price"])
        if params.get("sl") is not None:
            kwargs["sl"] = float(params["sl"])
        if params.get("tp") is not None:
            kwargs["tp"] = float(params["tp"])
        # Card af0b0301: forward the caller's stable intent id — the
        # broker-side registry dedupes retries (a same-id retry NEVER
        # routes a second ProtoOANewOrderReq; it returns the
        # awaited/recorded verdict).
        intent_id = params.get("intent_id")
        if intent_id is not None:
            intent_id = str(intent_id).strip()
            if not intent_id or len(intent_id) > 128:
                raise BrokerBadRequestError(
                    "send-order intent_id must be a non-empty string of at "
                    "most 128 characters"
                )
            kwargs["intent_id"] = intent_id
        order = fn(
            str(params["symbol"]),
            str(params.get("side", "buy")),
            otype,
            float(params["volume_lots"]),
            **kwargs,
        )
        # Card 121a3161: mirror the close branch (card 0b27abc1 r3) — a
        # verdict dict's own accepted/status/reason fields are authoritative
        # (a REJECTED verdict carries the clientOrderId as order_id, so
        # accepted-from-order-id reported refusals as accepted=True and
        # dropped the broker's refusal reason code entirely).
        if isinstance(order, dict):
            order_id = str(order.get("order_id") or "")
            accepted = bool(order.get("accepted"))
            status = str(order.get("status")
                         or ("submitted" if accepted else "submit_failed"))
            reason = order.get("reason")
        else:
            order_id = str(getattr(order, "order_id", None) or "")
            accepted = bool(order_id)
            status = str(getattr(order, "status", "submitted"))
            reason = None
        if not accepted:
            # Journal line: an open refusal must be visible in broker logs
            # with its reason (2026-11-20 diagnosis needed journal archaeology).
            logger.warning(
                "send-order submit failed for %s: status=%s reason=%s",
                params["symbol"], status, reason,
            )
        return {
            "order_id": order_id,
            "status": status,
            "action": "open",
            "symbol": str(params["symbol"]),
            "accepted": accepted,
            "reason": reason,
        }
    raise BrokerNotConnectedError(
        "owned session exposes no order API — order NOT routed (loud, no fabricated ack)"
    )


# ── CB3-lite trendbars source (deploy window, ef9b7775 chain) ────────────
# Wire contract (frozen in session_owner.fetch_trendbars docstring):
#   trendbars_fn(session, symbol, timeframe, start_ts, end_ts, limit=n)
#     → ≤n wire-shape dicts {ts, open, high, low, close, volume}, ascending,
#       ts = period-start epoch seconds, in-window, JSON-safe numbers.
# Served on THE owned session (RULE #1): symbol ids come from the session's
# own catalog machinery (SessionOrderApi._resolve_symbol_id — the
# fb673915-hardened SymbolsList+SymbolById path); the trendbar round-trip
# rides session.send exactly like every other dispatcher surface. Decode
# mirrors the standalone spot-feed adapter's fetch_trendbars (the
# production-proven divisor rule: tb_digits = 5 when symbol digits < 5,
# else digits; JPY magnitude guard warn-only) with ONE delta: explicit
# fromTimestamp/toTimestamp from the REQUESTED window instead of
# count-back-from-now (the drain needs historical windows, not recency).
_TRENDBARS_PERIOD_MINUTES = {
    "M1": 1, "M5": 5, "M15": 15, "M30": 30,
    "H1": 60, "H4": 240, "D1": 1440, "W1": 10080,
}
# ProtoOATrendbarPeriod enum values (verified against the installed SDK's
# spot-feed PERIOD_MAP — values proven live by the collector warmup
# seeding path).
_TRENDBAR_PERIOD_ENUM = {
    1: 1, 5: 5, 15: 7, 30: 8, 60: 9, 240: 10, 1440: 12, 10080: 13,
}
# Per-symbol digits cache (name → digits). The dispatcher serializes
# fetch-trendbars calls, so a plain dict is sufficient; misses do ONE
# ProtoOASymbolByIdReq detail round-trip (digits is descriptor-guarded
# like includeSymbols in broker_order_state.py).
_TRENDBARS_DIGITS_CACHE: dict[str, int] = {}


def _trendbars_symbol_digits(session: Any, symbol: str, symbol_id: int) -> int:
    cached = _TRENDBARS_DIGITS_CACHE.get(symbol)
    if cached is not None:
        return cached
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOASymbolByIdReq
    from ctrader_open_api.protobuf import Protobuf

    api = session._get_order_api()
    req = ProtoOASymbolByIdReq()
    req.ctidTraderAccountId = api._account_id
    req.symbolId.extend([int(symbol_id)])
    res = session.send(
        req, f"trendbars_digits_{uuid4().hex[:6]}", timeout=_SYMBOLS_TIMEOUT_S,
    )
    if res is None:
        raise TimeoutError(
            f"trendbars: ProtoOASymbolByIdReq timed out for {symbol!r} "
            "— digits unresolved (fail-closed, no bars decoded)"
        )
    payload = Protobuf.extract(res)
    sym = getattr(payload, "symbol", None)
    first = sym[0] if sym else None
    if first is None:
        raise RuntimeError(
            f"trendbars: ProtoOASymbolByIdRes unusable for {symbol!r}"
        )
    digits = int(getattr(first, "digits", 5) or 5)
    _TRENDBARS_DIGITS_CACHE[symbol] = digits
    return digits


def session_trendbars_fn(
    session: Any,
    symbol: str,
    timeframe: str,
    start_ts: int,
    end_ts: int,
    *,
    limit: int,
) -> list:
    """Production fetch-trendbars source on THE owned broker session.

    Read-only wire query (ProtoOAGetTrendbarsReq); never touches the order
    path, never opens a second session, never writes the store. Timeout or
    unusable response RAISES (loud, resume-safe) — never a silent empty
    page, which would mask a served window as an empty one.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAGetTrendbarsReq
    from ctrader_open_api.protobuf import Protobuf

    minutes = _TRENDBARS_PERIOD_MINUTES.get(str(timeframe).strip().upper())
    if minutes is None:
        raise BrokerBadRequestError(
            f"trendbars wiring: unknown timeframe {timeframe!r}"
        )
    period_enum = _TRENDBAR_PERIOD_ENUM.get(minutes)
    if period_enum is None:
        raise BrokerBadRequestError(
            f"trendbars wiring: no ProtoOATrendbarPeriod for {minutes!r}min"
        )
    api = session._get_order_api()
    symbol_id = api._resolve_symbol_id(symbol)
    digits = _trendbars_symbol_digits(session, symbol, symbol_id)
    tb_digits = 5 if digits < 5 else digits
    divisor = float(10 ** tb_digits)
    is_jpy = "JPY" in symbol.upper()

    req = ProtoOAGetTrendbarsReq()
    req.ctidTraderAccountId = api._account_id
    req.symbolId = int(symbol_id)
    req.period = period_enum
    req.count = int(min(limit, 5000))  # server MAX_TRENDBAR_COUNT ceiling
    req.fromTimestamp = int(start_ts) * 1000
    req.toTimestamp = int(end_ts) * 1000
    res = session.send(
        req,
        f"trendbars_{symbol}_{timeframe}_{uuid4().hex[:6]}",
        timeout=_SYMBOLS_TIMEOUT_S,
    )
    if res is None:
        raise TimeoutError(
            f"trendbars: ProtoOAGetTrendbarsReq timed out for "
            f"{symbol}/{timeframe} window {start_ts}..{end_ts} (fail-loud)"
        )
    payload = Protobuf.extract(res)
    if payload is None:
        raise RuntimeError(
            f"trendbars: response payload unusable for {symbol}/{timeframe}"
        )
    bars: list[dict] = []
    for tb in getattr(payload, "trendbar", []) or []:
        ts = int(getattr(tb, "utcTimestampInMinutes", 0)) * 60
        low_raw = int(getattr(tb, "low", 0))
        high_decoded = round((low_raw + int(getattr(tb, "deltaHigh", 0))) / divisor, 5)
        if is_jpy and high_decoded > 1000:
            logger.warning(
                "trendbars: JPY %s high=%.5f exceeds 1000 after decode "
                "(raw low=%d, divisor=%.0f, digits=%d) — possible precision "
                "mismatch",
                symbol, high_decoded, low_raw, divisor, digits,
            )
        bars.append({
            "ts": ts,
            "open": round((low_raw + int(getattr(tb, "deltaOpen", 0))) / divisor, 5),
            "high": high_decoded,
            "low": round(low_raw / divisor, 5),
            "close": round((low_raw + int(getattr(tb, "deltaClose", 0))) / divisor, 5),
            "volume": int(getattr(tb, "volume", 0)),
        })
    bars.sort(key=lambda r: r["ts"])
    return bars[:limit]


def _pb_enum_name(enum_type: Any, value: Any) -> str:
    """Proto enum value → human-readable name; unknown ints stay loud-ish.

    Never fabricated: an unmapped value degrades to ``UNKNOWN_<n>`` so a
    new provider enum member shows up as data, not as a wrong label
    (card 21f19906 provider-fact discipline).
    """
    try:
        return str(enum_type.Name(int(value)))
    except (ValueError, TypeError):
        return f"UNKNOWN_{int(value)}"


def _close_position_detail_dict(cpd: Any) -> dict | None:
    """ProtoOAClosePositionDetail → JSON-safe dict (raw money ints).

    Money fields stay RAW ints + ``money_digits`` — scaling by 10**n is
    the CONSUMER's job (one documented convention), never silently baked
    in here (card 21f19906: close reason is NOT on this wire message;
    consumers get no fabricated reason field).
    """
    if cpd is None:
        return None
    return {
        "entry_price": float(cpd.entryPrice),
        "gross_profit": int(cpd.grossProfit),
        "swap": int(cpd.swap),
        "commission": int(cpd.commission),
        "balance": int(cpd.balance),
        "quote_to_deposit_conversion_rate": float(cpd.quoteToDepositConversionRate),
        "closed_volume": int(cpd.closedVolume),
        "balance_version": int(cpd.balanceVersion),
        "pnl_conversion_fee": int(cpd.pnlConversionFee),
        "money_digits": int(cpd.moneyDigits),
    }


def session_deals_fn(
    session: Any,
    from_ms: int,
    to_ms: int,
    *,
    max_rows: int,
) -> list[dict]:
    """Production deals-history source on THE owned broker session.

    Read-only wire query (ProtoOADealListReq — the real SDK name of the
    message the card calls ``ProtoOAGetDealsListReq``;
    descriptor-verified, postmortem §1); never touches the order path,
    never opens a second session, never writes anything (single-session
    rule). Timeout or unusable response RAISES (loud, resume-safe) —
    never a silent empty page, which would mask a served window as an
    empty one.

    A provider page signaling ``hasMore`` while serving FEWER rows than
    asked is a contract contradiction → RuntimeError (loud; postmortem
    §2). The IPC layer (session_owner.deals_history) owns window
    filtering, ordering, truncation and cursor derivation from the
    returned rows.
    """
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOADealListReq
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOADealStatus,
        ProtoOATradeSide,
    )
    from ctrader_open_api.protobuf import Protobuf

    api = session._get_order_api()
    req = ProtoOADealListReq()
    req.ctidTraderAccountId = api._account_id
    req.fromTimestamp = int(from_ms)
    req.toTimestamp = int(to_ms)
    req.maxRows = int(max_rows)
    res = session.send(
        req,
        f"deals_{uuid4().hex[:6]}",
        timeout=_SYMBOLS_TIMEOUT_S,
    )
    if res is None:
        raise TimeoutError(
            f"deals-history: ProtoOADealListReq timed out for window "
            f"{from_ms}..{to_ms} (fail-loud)"
        )
    payload = Protobuf.extract(res)
    if payload is None:
        raise RuntimeError(
            f"deals-history: response payload unusable for window "
            f"{from_ms}..{to_ms}"
        )
    provider_has_more = bool(getattr(payload, "hasMore", False))
    raw_deals = list(getattr(payload, "deal", []) or [])
    if provider_has_more and len(raw_deals) < max_rows:
        raise RuntimeError(
            "deals-history: provider signaled hasMore=true while serving "
            f"{len(raw_deals)}/{max_rows} rows for window {from_ms}..{to_ms} "
            "— provider contract surprise, refusing to serve a truncated page"
        )
    deals: list[dict] = []
    for d in raw_deals:
        # F1 (Rin r1): the message field is closePositionDetail (camelCase
        # on the descriptor — verified live: HasField("close_position_detail")
        # raises ValueError). Both the attribute access and the HasField
        # string MUST use the descriptor-true name.
        cpd = (
            d.closePositionDetail
            if d.HasField("closePositionDetail")
            else None
        )
        deals.append({
            "deal_id": int(d.dealId),
            "order_id": int(d.orderId),
            "position_id": int(d.positionId),
            "volume": int(d.volume),
            "filled_volume": int(d.filledVolume),
            "symbol_id": int(d.symbolId),
            "created_ms": int(d.createTimestamp),
            "executed_ms": int(d.executionTimestamp),
            "last_update_ms": int(d.utcLastUpdateTimestamp),
            "execution_price": float(d.executionPrice),
            "trade_side": _pb_enum_name(ProtoOATradeSide, d.tradeSide),
            "deal_status": _pb_enum_name(ProtoOADealStatus, d.dealStatus),
            "margin_rate": float(d.marginRate),
            "commission": int(d.commission),
            "base_to_usd_conversion_rate": float(d.baseToUsdConversionRate),
            "money_digits": int(d.moneyDigits),
            "close_position_detail": _close_position_detail_dict(cpd),
        })
    return deals


def build_multi_account_dispatcher(
    owners: list["BrokerSessionOwner"],
    *,
    primary: "BrokerSessionOwner",
) -> Callable[[str, dict, int], dict]:
    """Aggregate IPC dispatcher across the per-account owners (card adeb77e3).

    Contract (envelope design decision 4):
    * ``status`` / ``health`` ignore ``params.account_id`` and always return
      the AGGREGATE payload: ALL legacy top-level fields stay PRIMARY-account
      truth; added keys ``accounts`` (str(id) → per-account snapshot) and
      ``accounts_held`` (sorted ids) carry the rest. ``health`` adds
      ``all_accounts_healthy`` (aggregates unhealthy when a secondary is
      halted). Single-key additive — legacy consumers unaffected.
    * ``ping`` ignores ``account_id`` (legacy shape; ``connected`` = the
      PRIMARY session).
    * every OTHER method routes to the account named by the OPTIONAL
      ``params.account_id`` (int; default = primary). Unknown/malformed
      account ids are request-shape errors (``E_BAD_REQUEST``) naming the
      held accounts — never a silent fallthrough to the primary.
    """
    tables = {owner.account_id: owner.build_dispatcher() for owner in owners}
    held = sorted(tables)

    def dispatch(method: str, params: dict, client_id: int = 0) -> dict:
        if method == "status":
            snap = primary.status_snapshot()
            snap["accounts"] = {
                str(owner.account_id): owner.status_snapshot() for owner in owners
            }
            snap["accounts_held"] = held
            return snap
        if method == "health":
            snap = primary.health_snapshot()
            accounts = {
                str(owner.account_id): owner.health_snapshot() for owner in owners
            }
            snap["accounts"] = accounts
            snap["all_accounts_healthy"] = all(
                bool(a.get("healthy")) for a in accounts.values()
            )
            return snap
        if method == "ping":
            return {"pong": True, "connected": primary.connected}
        raw_account = params.get("account_id", primary.account_id)
        if isinstance(raw_account, bool) or not isinstance(raw_account, int):
            raise BrokerBadRequestError(
                f"account_id must be an integer, got {raw_account!r} "
                f"(held accounts: {held})"
            )
        table = tables.get(raw_account)
        if table is None:
            raise BrokerBadRequestError(
                f"unknown account_id {raw_account} — broker holds accounts "
                f"{held} (card adeb77e3)"
            )
        return table(method, params, client_id)

    return dispatch


def _teardown_session(session: Any) -> None:
    """Graceful single-session teardown (order-api sweep → disconnect).

    Card af0b0301: sweep the order API BEFORE disconnect — pending
    order/close waiters must wake immediately (explicit
    indeterminate-shutdown verdict) instead of holding the teardown for
    the full 25s window (T0: stop-sigterm timeout).
    """
    if session is None:
        return
    order_api = getattr(session, "_order_api", None)
    if order_api is not None and hasattr(order_api, "shutdown"):
        try:
            order_api.shutdown()
        except Exception:  # noqa: BLE001 — teardown must complete
            logger.debug("order api shutdown sweep raised", exc_info=True)
    try:
        session.disconnect()
    except Exception:  # noqa: BLE001
        logger.debug("session disconnect during teardown raised", exc_info=True)


def run_broker(
    config: BrokerConfig,
    components: Components,
    *,
    stop_event: threading.Event | None = None,
    poll_cycles_limit: int | None = None,
) -> int:
    """Run the broker until SIGTERM or a loud halt. Returns the exit code.

    Card adeb77e3: ONE process, ONE socket, ONE pid flock (unchanged).
    Inside: ONE :class:`BrokerSessionOwner` PER ACCOUNT on the SAME
    supervisor loop — ``fire_due``/``drain_events``/``next_deadline`` run
    across owners each turn with the min() deadline, one poll. PRIMARY
    permanent halt exits the process (2); a SECONDARY permanent halt is
    loud non-fatal (that owner stops reconnecting; the rest keep serving).
    Teardown disconnects ALL owners' sessions, then releases the flock once.

    ``poll_cycles_limit`` exists for tests: bound the loop deterministically.
    """
    stop_event = stop_event or threading.Event()
    exit_code = 0

    def halt(code: int) -> None:
        nonlocal exit_code
        exit_code = code
        stop_event.set()

    config.apply_process_env()
    exit_code = 0
    ownership = SessionOwnership(config.pid_lock_path)
    owners: list[BrokerSessionOwner] = []
    # Pre-initialized: the finally-block teardown must be safe on ANY
    # startup-failure path (e.g. ownership conflict raises before the
    # server exists). CB2 r2 rin L2: no dead rebind.
    ipc_server: BrokerIPCServer | None = None
    try:
        # Card adeb77e3: registry validation BEFORE ownership acquire — a
        # duplicate account_id across stores is an exit-2 boot refusal.
        bindings = components.account_bindings
        validate_account_registry(bindings)
        # AC-2 (server-wide): a second broker/owner refuses LOUD, exits 2.
        ownership.acquire()
        for binding in bindings:
            owners.append(BrokerSessionOwner(
                config,
                session_factory=binding.session_factory,
                credential_store=binding.credential_store,
                token_lifecycle=binding.token_lifecycle,
                connection_manager=None,  # design decision 3: OWN manager
                strategy=None,  # …and OWN ReconnectStrategy per account
                positions_fn=components.positions_fn,
                orders_fn=components.orders_fn,
                account_id=binding.account_id,
                halt_cb=halt if binding.role == ROLE_PRIMARY else None,
                order_submit_fn=components.order_submit_fn,
                app_auth_fn=components.app_auth_fn,
                feed_source=binding.feed_source,
                trendbars_fn=components.trendbars_fn,
                deals_fn=components.deals_fn,
                role=binding.role,
            ))
        primary = owners[0]
        # NOTE (rin L2): the hub's broadcast closure late-binds ipc_server —
        # safe because owner.start() (and thus any broadcast) happens after
        # the assignment below; the closure makes the ordering explicit
        # instead of relying on textual assignment order.
        def _broadcast(frame: bytes, cids: list[int]) -> int:
            if ipc_server is None:
                return 0
            return ipc_server.broadcast(frame, cids)

        hub = FeedHub(broadcast_fn=_broadcast)
        for owner in owners:
            owner._hub = hub  # the owners were constructed before the IPC server
        if len(owners) == 1:
            # Single-account mode: THE dispatcher, IPC surface field-
            # identical to the pre-adeb77e3 broker (legacy keys unchanged;
            # snapshot payloads carry additive role/halted/halted_reason
            # keys legacy JSON consumers ignore — rin r1 L1; rollback
            # contract, envelope M4c).
            dispatcher = primary.build_dispatcher()
        else:
            dispatcher = build_multi_account_dispatcher(owners, primary=primary)
        ipc_server = BrokerIPCServer(
            config.resolved_socket_path,
            dispatcher,
            max_clients=config.ipc_max_clients,
            on_client_drop=hub.drop,
        )
        for owner in owners:
            owner.ipc_stats_cb = ipc_server.stats
            owner.lifecycle_gate_cb = ipc_server.lifecycle_transition
            owner.positions_push_dispatch_cb = ipc_server.schedule_positions_push
        ipc_server.start()
        for owner in owners:
            owner.start()
        # Card 48f9f9bf: telemetry-only tick-receipt counter, wired INSIDE the
        # loop (no new thread → teardown is the loop's own teardown).
        # adeb77e3 multi-account merge note: one shared counter wired across
        # ALL binding feed sources (primary + secondary accounts) so the
        # per-interval line reports aggregate server-receipt traffic.
        receipt_counter = _wire_tick_receipt_counters(
            [b.feed_source for b in bindings])
        last_receipt_log = time.monotonic()
        logger.info(
            "Broker loop running (accounts=%s socket=%s pid_lock=%s tick_receipt_telemetry=%s)",
            [owner.account_id for owner in owners],
            config.resolved_socket_path, config.pid_lock_path,
            "on" if receipt_counter is not None else "off",
        )

        cycles = 0
        while not stop_event.is_set():
            for owner in owners:
                owner.fire_due()
            # CB2 r2 (rin M3): drain adapter-thread feed events ON THE LOOP
            # THREAD before polling — every hub fanout and selector
            # mutation stays single-threaded.
            for owner in owners:
                owner.drain_events()
            deadlines = [
                d for d in (owner.next_deadline() for owner in owners)
                if d is not None
            ]
            timeout = config.poll_timeout_s
            if deadlines:
                timeout = max(0.02, min(timeout, min(deadlines) - time.monotonic()))
            ipc_server.poll(timeout)
            # Card 48f9f9bf: ONE periodic INFO line per interval — aggregate
            # + per-symbol-class tick receipts, emitted even for zero-tick
            # intervals (zero is the outage signal, not an excuse to skip).
            now = time.monotonic()
            if (
                receipt_counter is not None
                and now - last_receipt_log >= _TICK_RECEIPT_LOG_INTERVAL_S
            ):
                last_receipt_log = now
                snap = receipt_counter.drain()
                logger.info(
                    "Tick receipts: interval=%.0fs total=%d per_symbol=%s stale=%s",
                    _TICK_RECEIPT_LOG_INTERVAL_S,
                    snap["total"],
                    snap["per_symbol"] or "{}",
                    snap["stale"] or "[]",
                )
            if poll_cycles_limit is not None:
                cycles += 1
                if cycles >= poll_cycles_limit:
                    break
        # SIGTERM / halt → graceful teardown.
    except BrokerError as exc:
        logger.critical("Broker startup failed LOUD: %s", exc)
        return 2
    except Exception as exc:  # noqa: BLE001 — last-resort loud crash
        logger.exception("Broker crashed: %s", exc)
        return 3
    finally:
        if ipc_server is not None:
            ipc_server.close()
        for owner in owners:
            _teardown_session(owner.session)
        ownership.release()

    if exit_code:
        logger.critical("Broker halting with exit code %d (human-required)", exit_code)
    else:
        logger.info("Broker stopped cleanly")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    """CLI entry (``python3 -m ctrader_broker``)."""
    import argparse
    import signal

    parser = argparse.ArgumentParser(description="Ayumi cTrader connection broker (CB1)")
    parser.add_argument("--root", default=None, help="canonical checkout root override")
    parser.add_argument("--socket", default=None, help="IPC socket path override")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    overrides: dict[str, str] = {}
    if args.root:
        overrides["AYUMI_BROKER_ROOT"] = args.root
    if args.socket:
        overrides["AYUMI_CTRADER_BROKER_SOCKET"] = args.socket

    import os

    env = dict(os.environ)
    env.update(overrides)
    config = BrokerConfig.from_env(env)

    stop_event = threading.Event()

    def _on_term(_signum: int, _frame: Any) -> None:
        logger.info("SIGTERM received — stopping broker")
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    return run_broker(config, build_components(config), stop_event=stop_event)
