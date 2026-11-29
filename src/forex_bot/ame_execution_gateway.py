"""AME ExecutionGateway — the SOLE order-submit path (REQ AME-15).

Slice C (card 279bb0e1-6413-4d96-a4d7-3de530197b4f). Golden spec AME-15:

- **No code path may submit, modify, or close an order around the
  RiskAuthority.** Every order request is gated by ``RiskAuthority.check``
  (kill-switch -> global -> per-strategy -> execute) inside ``submit``
  BEFORE any transport is touched.
- **The OpenAPI order client is not exported outside SessionLayer /
  ExecutionGateway.** Slice C ships the authority-gated path with an
  injected ``transport`` seam; the real transport (composing the cTrader
  OpenAPI order client) is wired at SessionLayer/EG during the supervised
  cutover (Slice E, AME-17) and lazy-imports the client INSIDE this
  module's boundary — no AME module may import or re-export the order
  client (guard-tested).
- **Attribution (AME-7):** every order carries the broker label
  ``ame:<strategy_id>`` and journals an order row with the full S3
  attribution set.

Reconciliation loop (AME-15): broker open positions vs journal-attributed
open orders on a <= 30s cadence; any mismatch journals a **P0** row and is
surfaced in the status snapshot via ``reconciliation_snapshot``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

import ame_journal as ajrn

logger = logging.getLogger("ayumi.ame.execution_gateway")

#: Broker attribution label prefix (AME-7, Owner 2026-11-03 ruling).
ORDER_LABEL_PREFIX = "ame:"

#: AME-15 reconciliation cadence ceiling (seconds).
RECONCILIATION_CADENCE_CAP = 30.0

# ── Slice E transport-source registry (card 3befa5e6) ─────────────────────
#
# The SessionLayer -> ExecutionGateway composition seam (ADR-1: one process
# owns one cTrader session). When SessionLayer.acquire_session() succeeds on
# the real path it composes a CtraderOrderTransport onto the SessionHandle
# and registers a source here; an engine-level ExecutionGateway — built
# without a per-instance transport — resolves the registered source at its
# first submit. Explicitly injected/attached transports always win.


class GatewayError(RuntimeError):
    """Order-path fault that is NOT a risk rejection (e.g. unwired transport)."""


_transport_source_lock = threading.Lock()
_transport_source: Callable[[], object | None] | None = None


def register_transport_source(provider: Callable[[], object | None]) -> None:
    """Register the process-wide transport source (Slice E seam).

    ``provider`` is a zero-arg callable returning the session's transport
    object (or None while no real session exists). SessionLayer's real
    acquisition path registers ``lambda: handle.order_transport`` so a
    gateway built before/without an explicit transport still finds the
    session's order path at first submit. One process, one session (ADR-1):
    a second registration replaces the first.
    """
    global _transport_source
    with _transport_source_lock:
        _transport_source = provider


def clear_transport_source() -> None:
    """Drop the registered transport source (test hygiene / teardown)."""
    global _transport_source
    with _transport_source_lock:
        _transport_source = None


def _registered_transport_source() -> Callable[[], object | None] | None:
    with _transport_source_lock:
        return _transport_source


@dataclass(frozen=True)
class OrderRequest:
    """One order request — attribution fields are mandatory (AME-7)."""

    strategy_id: str
    symbol: str
    tf: int
    side: str
    volume: float
    risk_fraction: float
    reason: str


class ExecutionGateway:
    """Risk-gated, attributed, sole order-submit path + reconciliation."""

    def __init__(
        self,
        *,
        risk,  # ame_risk.RiskAuthority
        journal: ajrn.JournalBus,
        transport: Callable[[dict], dict] | None = None,
    ) -> None:
        self._risk = risk
        self._journal = journal
        self._transport = transport
        self._recon_lock = threading.Lock()
        # Slice E: registry-resolved transport, resolved ONCE per instance
        # (first submit that needs it) and cached under its own small lock.
        self._transport_lock = threading.Lock()
        self._registry_transport: object | None = None
        self._registry_transport_resolved = False
        self._recon_stop = threading.Event()
        self._recon_thread: threading.Thread | None = None
        self._recon_last: dict = {
            "state": "not_started",
            "cadence_seconds": None,
            "mismatch_count": 0,
            "last_check": None,
            "last_mismatch": None,
        }

    # ── transport seams (Slice C injection + Slice E registry) ────────────

    def attach_transport(self, transport: Callable[[dict], dict]) -> None:
        """Attach an explicit per-instance transport (Slice E seam).

        Precedence in ``submit``: an attached/injected transport always wins
        over the process-wide registry source (test fakes, mock engines,
        deliberate overrides).
        """
        self._transport = transport

    def _registry_transport_once(self) -> object | None:
        """Resolve the registered source ONCE per instance; cache the result.

        The resolved value (transport OR None) is cached so the source is
        consulted exactly once per gateway instance.
        """
        with self._transport_lock:
            if not self._registry_transport_resolved:
                self._registry_transport_resolved = True
                source = _registered_transport_source()
                self._registry_transport = source() if source is not None else None
            return self._registry_transport

    # ── the sole submit path ────────────────────────────────────────────────

    def submit(self, request: OrderRequest, *, now: datetime | None = None) -> dict:
        """Gate, label, submit, journal. The ONLY legal order path.

        Raises ``GatewayError`` when no transport is wired (Slice C: the
        real transport lands at cutover; mock/paper runs inject a fake;
        Slice E: the SessionLayer registry supplies the composed transport).
        Risk rejections return a structured result — the rejection is
        already journaled by the RiskAuthority with its gate.
        """
        now = now or datetime.now(timezone.utc)
        label = f"{ORDER_LABEL_PREFIX}{request.strategy_id}"
        decision = self._risk.check(
            strategy_id=request.strategy_id, symbol=request.symbol,
            tf=request.tf, risk_fraction=request.risk_fraction, now=now,
        )
        if not decision.allowed:
            return {
                "submitted": False,
                "label": label,
                "gate": decision.gate,
                "reason": decision.reason,
            }
        transport = self._transport
        if transport is None:
            transport = self._registry_transport_once()
        if transport is None:
            # Loud, not silent: an unwired transport is a wiring fault, not
            # a risk rejection — no order row is journaled (nothing happened).
            raise GatewayError(
                "ExecutionGateway has no order transport wired — the real "
                "cTrader order transport composes at SessionLayer/EG during "
                "cutover (Slice E, AME-17); inject `transport` for tests/mock"
            )
        payload = {
            "label": label,
            "strategy_id": request.strategy_id,
            "symbol": request.symbol,
            "tf": request.tf,
            "side": request.side,
            "volume": request.volume,
            "risk_fraction": request.risk_fraction,
            "reason": request.reason,
            "ts": ajrn.utc_now_iso(),
        }
        response = transport(payload)
        self._risk.record_trade(strategy_id=request.strategy_id, now=now)
        row = self._journal.journal_order(
            strategy_id=request.strategy_id, symbol=request.symbol,
            tf=request.tf, reason=request.reason, label=label,
            order_ref=(response or {}).get("order_id"),
            detail={"side": request.side, "volume": request.volume},
        )
        logger.info(
            "[AME EG] order submitted slot=%s label=%s ref=%s",
            request.strategy_id, label, row.get("order_ref"),
        )
        return {
            "submitted": True,
            "label": label,
            "journal_row": row,
            "response": response,
            "decision": "allow",
        }

    # ── reconciliation loop (AME-15) ────────────────────────────────────────

    def start_reconciliation(
        self, *, broker_positions_provider: Callable[[], int | None],
        cadence: float = RECONCILIATION_CADENCE_CAP,
    ) -> None:
        """Compare broker vs journals every ``cadence`` seconds (<= 30s cap).

        Idempotent: a second start on a live loop is a no-op.
        """
        cadence = min(float(cadence), RECONCILIATION_CADENCE_CAP)
        with self._recon_lock:
            if self._recon_thread is not None and self._recon_thread.is_alive():
                return
            self._recon_stop.clear()
            self._recon_last["cadence_seconds"] = cadence
            self._recon_last["state"] = "running"
            self._recon_thread = threading.Thread(
                target=self._reconciliation_loop,
                args=(broker_positions_provider, cadence),
                name="ame-reconciliation", daemon=True,
            )
            self._recon_thread.start()
        logger.info("[AME EG] reconciliation loop started cadence=%.1fs (cap %.0fs)",
                    cadence, RECONCILIATION_CADENCE_CAP)

    def stop_reconciliation(self) -> None:
        with self._recon_lock:
            self._recon_stop.set()
            thread = self._recon_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._recon_lock:
            self._recon_thread = None
            if self._recon_last.get("state") == "running":
                self._recon_last["state"] = "stopped"

    def _reconciliation_loop(self, provider: Callable[[], int | None], cadence: float) -> None:
        while not self._recon_stop.wait(cadence):
            try:
                self.reconcile_once(provider)
            except Exception as exc:  # noqa: BLE001 — loop survives provider faults
                logger.error("[AME EG] reconciliation pass failed: %s", exc)

    def reconcile_once(self, broker_positions_provider: Callable[[], int | None]) -> dict:
        """One broker-vs-journals comparison; mismatch journals P0 (AME-15)."""
        broker = broker_positions_provider()
        broker_count = int(broker) if broker is not None else 0
        journal_open = sum(
            1 for row in self._journal.read_rows(ajrn.ORDERS) if row.get("open_position")
        )
        mismatch = broker_count != journal_open
        snapshot = {
            "state": "running",
            "last_check": ajrn.utc_now_iso(),
            "broker_open_positions": broker_count,
            "journal_open_orders": journal_open,
            "mismatch": mismatch,
            "mismatch_count": self._recon_last.get("mismatch_count", 0),
            "cadence_seconds": self._recon_last.get("cadence_seconds"),
        }
        if mismatch:
            snapshot["mismatch_count"] = int(snapshot["mismatch_count"]) + 1
            self._journal.journal_rejection(
                strategy_id=ajrn.RECONCILIATION_ACTOR, symbol=ajrn.ACCOUNT_SYMBOL,
                tf=0, gate="reconciliation",
                reason=(
                    f"broker/journal mismatch: broker open positions "
                    f"({broker_count}) != journal-attributed open orders "
                    f"({journal_open})"
                ),
                kind="reconciliation_mismatch", severity="P0",
            )
            logger.error(
                "[AME EG] RECONCILIATION MISMATCH (P0): broker=%d journal=%d",
                broker_count, journal_open,
            )
        with self._recon_lock:
            self._recon_last = snapshot
        return snapshot

    def reconciliation_snapshot(self) -> dict:
        """Status-surface view of the reconciliation loop (AME-15)."""
        with self._recon_lock:
            return dict(self._recon_last)
