"""Startup placeholder-symbol resolution for ladder-managed positions.

Card c25adf0c (Rework 2, design shape A hardened): on the demo/live broker
surface, reconcile `positions` rows may carry a placeholder symbol
(``SYMBOL_4``, all-digit ids, or empty) when the symbol catalog is
unresolved. The SL amender must fail closed on those rows — but a pure
fail-closed refusal means EVERY amend on every live position is refused,
forever, because a rehydrated pid never learns its symbol.

This resolver repairs that ONCE per process, per pid:

1. ONE read-only ``deals-history`` IPC page, filtered client-side to the
   pid → ``symbol_id`` + latest ``execution_price`` + ``executed_ms``
   (wire fields per the frozen deals-history contract, card 21f19906).
2. ONE ``fetch-trendbars`` request per CONFIGURED symbol covering the
   execution timestamp → the symbol whose bar range at/near ``executed_ms``
   contains the execution price (within bar high/low, or within 1% of
   close) is the match.
3. UNIQUE match required. Ambiguous (2+) or zero matches → cache NOTHING,
   log CRITICAL loud, back off. Amend stays refused (fail-closed) and the
   resolver retries after the backoff window — never in a tight loop.

Cache is keyed by ``(pid, symbol_id)``: a later observation of a DIFFERENT
symbol_id for the pid drops the cached entry (logged). After a successful
match the resolved symbol's current tick is sanity-checked against the
execution price (within 10%) before caching — mismatch → refuse loud,
cache nothing.

Resolution runs ONLY for placeholder rows, never blocks startup, and costs
at most one deals-history attempt per pid per backoff window.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

logger = logging.getLogger("adapters.ctrader.placeholder_symbol_resolver")

#: After a FAILED resolve attempt for a pid, wait this long before the
#: next attempt (bounded: once per pid per backoff window — never a
#: tight loop).
DEFAULT_BACKOFF_S = 300.0

#: How far around the execution timestamp (seconds) to pull trendbars.
DEFAULT_TRENDBAR_WINDOW_S = 3600

#: Execution price within this fraction of a bar's close also matches
#: (price may sit just outside the served high/low due to spread).
DEFAULT_PRICE_TOLERANCE = 0.01

#: Sanity gate: resolved symbol's current tick must agree with the
#: position's execution price within this fraction.
DEFAULT_ENTRY_TOLERANCE = 0.10

#: deals-history lookback window for finding the position's opening deal.
DEALS_LOOKBACK_MS = 90 * 24 * 3600 * 1000

#: One deals-history PAGE limit. The broker hard-validates limit in
# 1..100 (card c25adf0c, R3 live smoke: limit=200 → BrokerProtocolError
# on every production request). If the pid is not on the first page we
# page forward by keyset at most DEALS_MAX_PAGES times.
DEALS_PAGE_LIMIT = 100

#: Bounded keyset continuation: at most this many deals-history pages
#: (including the first) per resolve attempt.
DEALS_MAX_PAGES = 3

#: One fetch-trendbars PAGE limit. Mirrors the frozen wire contract's
#: ``protocol.MAX_TRENDBARS_PER_PAGE`` (500) — the broker hard-validates
#: limit in 1..500. The resolver serves ONE page per symbol per attempt
#: (bounded exactly like the typed client path with ``max_pages=1``);
#: ``has_more`` continuation is deliberately NOT followed.
TRENDBARS_PAGE_LIMIT = 500

#: A cached pairing is re-validated against a fresh reconcile row at
#: most once per this interval (bounded — never per-tick IPC).
CACHE_REVALIDATE_S = 60.0


def is_placeholder_symbol(value: Any) -> bool:
    """True when ``value`` is empty, all-digit, or a ``SYMBOL_`` label —
    anything that is NOT a real broker symbol name."""
    sym = str(value or "").strip()
    return (not sym) or sym.isdigit() or sym.upper().startswith("SYMBOL_")


def _side_to_direction(side: Any) -> Optional[str]:
    name = str(side or "").upper()
    return {"BUY": "long", "SELL": "short"}.get(name)


class PlaceholderSymbolResolver:
    """Resolves pid → real symbol name for placeholder reconcile rows.

    One instance per process (per feed). Not thread-safe by itself; the
    SL amender path is serialized by the ladder controller.
    """

    def __init__(
        self,
        feed: Any,
        configured_symbols: Any,
        *,
        timeframe: str = "M1",
        trendbar_window_s: int = DEFAULT_TRENDBAR_WINDOW_S,
        price_tolerance: float = DEFAULT_PRICE_TOLERANCE,
        entry_tolerance: float = DEFAULT_ENTRY_TOLERANCE,
        backoff_s: float = DEFAULT_BACKOFF_S,
    ) -> None:
        self._feed = feed
        seen: list[str] = []
        for raw in configured_symbols or []:
            name = str(raw or "").strip().upper().replace("/", "")
            if name and name not in seen:
                seen.append(name)
        self._symbols = seen
        self._timeframe = str(timeframe).upper()
        self._window_s = int(trendbar_window_s)
        self._price_tol = float(price_tolerance)
        self._entry_tol = float(entry_tolerance)
        self._backoff_s = float(backoff_s)
        # pid → {"symbol_id": int, "symbol": str, "direction": str|None}
        self._cache: dict[int, dict[str, Any]] = {}
        # pid → monotonic time of the next permitted resolve attempt
        self._next_attempt: dict[int, float] = {}

    # ── cache surface ──────────────────────────────────────────────────

    def cached(self, pid: Any) -> tuple[Optional[str], Optional[str], bool]:
        """Return ``(symbol, direction, stale)`` from cache.

        The cache key is (pid, symbol_id): an entry only exists because a
        deals-history page proved that pairing. ``stale`` is True once
        the entry has not been re-validated against a reconcile row for
        CACHE_REVALIDATE_S — the caller then does ONE reconcile lookup
        and honors any symbol_id flip via :meth:`invalidate`. A caller
        that LATER observes a different symbol_id for the pid must call
        :meth:`invalidate` in any case."""
        entry = self._cache.get(int(pid))
        if entry is None:
            return (None, None, False)
        age = time.monotonic() - float(entry.get("cached_monotonic", 0.0))
        return (entry.get("symbol"), entry.get("direction"), age >= CACHE_REVALIDATE_S)

    def invalidate(
        self,
        pid: Any,
        *,
        observed_symbol_id: Any = None,
        observed_symbol: Any = None,
    ) -> bool:
        """Drop the cached entry when a fresh observation contradicts it.

        Called from the amend fallback when a later reconcile row shows a
        different ``symbol_id`` (or a real symbol disagreeing with the
        cached name). Returns True when an entry was dropped."""
        key = int(pid)
        entry = self._cache.get(key)
        if entry is None:
            return False
        flipped = False
        if observed_symbol_id is not None:
            try:
                flipped = int(observed_symbol_id) != int(entry["symbol_id"])
            except (TypeError, ValueError):
                flipped = False
        if not flipped and observed_symbol and not is_placeholder_symbol(observed_symbol):
            flipped = str(observed_symbol).upper() != str(entry["symbol"]).upper()
        if flipped:
            logger.warning(
                "placeholder-symbol resolver: pid %s cached as %s "
                "(symbol_id=%s) but reconcile now shows symbol_id=%r "
                "symbol=%r — cache INVALIDATED (will re-resolve on next "
                "attempt)",
                key, entry["symbol"], entry["symbol_id"],
                observed_symbol_id, observed_symbol,
            )
            self._cache.pop(key, None)
        return flipped

    # ── resolution ─────────────────────────────────────────────────────

    def resolve(self, pid: Any) -> Optional[str]:
        """Resolve ``pid`` → real symbol name, or None (fail-closed).

        At most ONE attempt per pid per backoff window. On success the
        (pid, symbol_id) → symbol pair is cached; ambiguous/zero matches
        cache nothing and log CRITICAL."""
        key = int(pid)
        entry = self._cache.get(key)
        if entry is not None:
            # The (pid, symbol_id) pairing survived the caller's re-
            # validation reconcile (no flip observed) — re-stamp and reuse.
            entry["cached_monotonic"] = time.monotonic()
            return entry.get("symbol")
        now = time.monotonic()
        if now < self._next_attempt.get(key, 0.0):
            logger.debug(
                "placeholder-symbol resolver: pid %s in backoff until "
                "%.0fs — skipping attempt", key,
                self._next_attempt[key] - now,
            )
            return None
        # Arm the backoff BEFORE the attempt: exactly one IPC attempt per
        # pid per window, whatever the outcome.
        self._next_attempt[key] = now + self._backoff_s

        client = getattr(self._feed, "_client", None)
        if client is None:
            logger.error(
                "placeholder-symbol resolver: pid %s — feed has no broker "
                "client; cannot resolve (fail-closed, retried after backoff)",
                key,
            )
            return None

        deal = self._latest_deal(client, key)
        if deal is None:
            return None
        try:
            symbol_id = int(deal["symbol_id"])
            exec_price = float(deal["execution_price"])
            executed_ms = int(deal["executed_ms"])
        except (KeyError, TypeError, ValueError):
            logger.critical(
                "placeholder-symbol resolver: pid %s — deals-history row "
                "unusable (missing/garbled symbol_id/execution_price/"
                "executed_ms): %r — caching NOTHING, fail-closed, will "
                "retry after backoff", key, deal,
            )
            return None
        direction = _side_to_direction(deal.get("trade_side"))

        # A retry after a previous failure may have cached nothing, but if
        # an older cache entry (dropped only via invalidate) had this pid
        # under a DIFFERENT symbol_id, that flip is stale cache — drop it.
        old = self._cache.get(key)
        if old is not None and old.get("symbol_id") != symbol_id:
            logger.warning(
                "placeholder-symbol resolver: pid %s cached symbol_id=%s "
                "but deals-history now says %s — cache INVALIDATED",
                key, old.get("symbol_id"), symbol_id,
            )
            self._cache.pop(key, None)

        matches = self._match_trendbars(client, key, symbol_id, exec_price, executed_ms)
        if len(matches) != 1:
            logger.critical(
                "placeholder-symbol resolver: pid %s — %d trendbar matches "
                "(%s) for symbol_id=%s execution_price=%s executed_ms=%s — "
                "AMBIGUOUS OR ZERO MATCH; caching NOTHING, fail-closed "
                "(amend stays refused, retried after %.0fs backoff)",
                key, len(matches), matches, symbol_id, exec_price,
                executed_ms, self._backoff_s,
            )
            return None
        name = matches[0]

        if not self._entry_price_sane(name, exec_price, key):
            return None

        self._cache[key] = {
            "symbol_id": symbol_id,
            "symbol": name,
            "direction": direction,
            "cached_monotonic": time.monotonic(),
        }
        # success ends this pid's failed-attempt backoff window (a later
        # invalidate + re-resolve is a fresh pairing, a fresh attempt)
        self._next_attempt.pop(key, None)
        logger.info(
            "placeholder-symbol resolver: pid %s → %s (symbol_id=%s, "
            "execution_price=%s, direction=%s)",
            key, name, symbol_id, exec_price, direction,
        )
        return name

    # ── internals ──────────────────────────────────────────────────────

    def _latest_deal(self, client: Any, key: int) -> Optional[dict[str, Any]]:
        """Bounded read-only deals-history paging (≤ DEALS_MAX_PAGES pages
        of DEALS_PAGE_LIMIT ≤ 100 each), filtered to the pid.

        Works against BOTH client surfaces: a typed client exposing
        ``deals_history`` (auto-paging, one merged call), and a raw
        ``request(method, params)``-only client (manual keyset paging
        under the frozen deals-history wire contract).
        """
        to_ms = int(time.time() * 1000)
        from_ms = to_ms - DEALS_LOOKBACK_MS
        typed_deals = getattr(client, "deals_history", None)
        if callable(typed_deals):
            try:
                reply = typed_deals(
                    from_ms,
                    to_ms,
                    page_limit=DEALS_PAGE_LIMIT,
                    max_pages=DEALS_MAX_PAGES,
                    timeout_s=30.0,
                )
            except Exception as exc:  # noqa: BLE001 — resolver failure is non-fatal
                logger.error(
                    "placeholder-symbol resolver: pid %s — deals-history IPC "
                    "failed (%r) — caching NOTHING, fail-closed, will retry "
                    "after backoff", key, exc,
                )
                return None
            deals = reply.get("deals") if isinstance(reply, dict) else None
            if not isinstance(deals, list):
                logger.error(
                    "placeholder-symbol resolver: pid %s — deals-history reply "
                    "missing deals list: %r — fail-closed", key, reply,
                )
                return None
            mine = [
                d for d in deals
                if isinstance(d, dict) and str(d.get("position_id")) == str(key)
            ]
            if mine:
                return max(mine, key=lambda d: int(d.get("executed_ms", 0) or 0))
            return None
        # Raw request()-only surface (e.g. BrokerFeedClient): manual keyset
        # paging under the frozen deals-history wire contract, same page
        # budget and limit bounds as the typed path.
        page_from_ms = from_ms
        for _page in range(DEALS_MAX_PAGES):
            try:
                reply = client.request(
                    "deals-history",
                    {
                        "from_ms": page_from_ms,
                        "to_ms": to_ms,
                        "limit": DEALS_PAGE_LIMIT,
                    },
                    timeout_s=30.0,
                )
            except Exception as exc:  # noqa: BLE001 — resolver failure is non-fatal
                logger.error(
                    "placeholder-symbol resolver: pid %s — deals-history IPC "
                    "failed (%r) — caching NOTHING, fail-closed, will retry "
                    "after backoff", key, exc,
                )
                return None
            deals = reply.get("deals") if isinstance(reply, dict) else None
            if not isinstance(deals, list):
                logger.error(
                    "placeholder-symbol resolver: pid %s — deals-history reply "
                    "missing deals list: %r — fail-closed", key, reply,
                )
                return None
            mine = [
                d for d in deals
                if isinstance(d, dict) and str(d.get("position_id")) == str(key)
            ]
            if mine:
                return max(mine, key=lambda d: int(d.get("executed_ms", 0) or 0))
            # pid not on this page — continue by keyset only if the broker
            # says more pages exist, within the bounded page budget.
            if not reply.get("has_more") or not reply.get("next_from_ms"):
                break
            page_from_ms = int(reply["next_from_ms"])

    def _trendbars_page(
        self,
        client: Any,
        name: str,
        start_s: int,
        end_s: int,
    ) -> dict[str, Any]:
        """ONE fetch-trendbars page for ``name`` over [start_s, end_s].

        Typed clients (``fetch_trendbars`` present) get the auto-paging
        method pinned to ``max_pages=1`` — exactly today's bound. Raw
        ``request()``-only clients (e.g. BrokerFeedClient) get the frozen
        wire shape ``{symbol, timeframe, start_ts, end_ts, limit}`` with
        ``limit ≤ TRENDBARS_PAGE_LIMIT``; one page, ``has_more`` not
        followed — same single-page bound, no resolution-semantics change.
        """
        typed = getattr(client, "fetch_trendbars", None)
        if callable(typed):
            return typed(name, self._timeframe, start_s, end_s, max_pages=1)
        return client.request(
            "fetch-trendbars",
            {
                "symbol": name,
                "timeframe": self._timeframe,
                "start_ts": start_s,
                "end_ts": end_s,
                "limit": TRENDBARS_PAGE_LIMIT,
            },
            timeout_s=30.0,
        )

    def _match_trendbars(
        self,
        client: Any,
        key: int,
        symbol_id: int,
        exec_price: float,
        executed_ms: int,
    ) -> list[str]:
        """ONE fetch-trendbars request per CONFIGURED symbol covering the
        execution timestamp; return every agreeing symbol name."""
        matches: list[str] = []
        exec_s = executed_ms // 1000
        start_s = exec_s - self._window_s
        end_s = exec_s + 60
        for name in self._symbols:
            try:
                res = self._trendbars_page(client, name, start_s, end_s)
            except Exception as exc:  # noqa: BLE001 — one bad symbol must not kill the sweep
                logger.warning(
                    "placeholder-symbol resolver: pid %s — fetch-trendbars "
                    "%s failed (%r) — symbol skipped", key, name, exc,
                )
                continue
            bars = res.get("bars") if isinstance(res, dict) else None
            if not isinstance(bars, list) or not bars:
                continue
            bar = None
            for b in bars:
                if int(b.get("ts", 0)) <= exec_s:
                    bar = b
            if bar is None:
                bar = bars[0]  # execution before the first served bar
            try:
                low = float(bar["low"])
                high = float(bar["high"])
                close = float(bar["close"])
            except (KeyError, TypeError, ValueError):
                continue
            in_range = low <= exec_price <= high
            near_close = abs(exec_price - close) <= self._price_tol * abs(close)
            if in_range or near_close:
                matches.append(name)
        return matches

    def _entry_price_sane(self, name: str, exec_price: float, key: int) -> bool:
        """Sanity gate: the resolved symbol's CURRENT tick must agree with
        the position's execution price (within 10%). No tick available →
        warn and proceed (the amend path's own ref-price gate still fails
        closed); outright disagreement → refuse loud, cache nothing."""
        get_tick = getattr(self._feed, "get_tick", None)
        tick = None
        if callable(get_tick):
            try:
                tick = get_tick(name)
            except Exception as exc:  # noqa: BLE001 — tick trouble is non-fatal here
                logger.warning(
                    "placeholder-symbol resolver: pid %s — get_tick(%s) "
                    "failed (%r); skipping tick sanity check", key, name, exc,
                )
        if tick is None:
            logger.warning(
                "placeholder-symbol resolver: pid %s — no current tick for "
                "%s; tick sanity check SKIPPED (amend ref-price gate still "
                "applies)", key, name,
            )
            return True
        bid = float(getattr(tick, "bid", 0.0) or 0.0)
        ask = float(getattr(tick, "ask", 0.0) or 0.0)
        mid = (bid + ask) / 2.0 if (bid and ask) else (bid or ask)
        if mid and abs(mid - exec_price) > self._entry_tol * abs(exec_price):
            logger.critical(
                "placeholder-symbol resolver: pid %s — resolved %s but its "
                "current tick mid=%s disagrees with execution_price=%s "
                "(>%.0f%%) — REFUSING, caching NOTHING, will retry after "
                "backoff", key, name, mid, exec_price, self._entry_tol * 100,
            )
            return False
        return True
