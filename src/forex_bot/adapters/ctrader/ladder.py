"""Scaled-exit ladder state machine — L2 variant (card 7ca2d6d2).

Design source: ``data/reports/scaled-exit-ladder-variant-design-2026-11-25.md``
(card ecf8b949, approved). This module implements the three NEW surfaces the
design names:

1. **Ladder state machine** (§2.3): staged exits — per-rung slice close
   (percentage of ORIGINAL volume) + SL amend to the rung's SL level —
   driven per tick by fillable-side prices. Idempotency via per-position
   ``LadderState`` (mirrors the ``tp_levels_fired`` pattern, P7).
2. **Volume-aware close classifier** (§4.2): ``classify_close`` +
   ``LadderController.resolve_close`` — a close event for a ladder-managed
   position is classified PARTIAL (slice close: no sizer slot release, no
   terminal trading.db row, no streak update) or TERMINAL (existing close
   path, byte-identical). This is the seam that stops a ladder slice from
   releasing the whole sizer risk slot (R4 zero-tolerance telemetry).
3. **Paired variant cell + shadow reach gate** (§7 / §6): ``PAIRED_CELL_L2``
   cell spec and ``ReachGateShadow`` — logs would-take/would-skip per entry,
   blocks NOTHING (shadow mode per the owner's full-force ruling resolution).

No live behavior change without certification: the engine activates the
ladder only when ``ForwardTestConfig.ladder_variant`` is set (default None
= F1-family baseline, fully inert), and the broker slice-close/SL-amend
executors are injected at certification time.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .models import TradeDirection

# card 0afb8779: typed price-side amend refusal (structured E_WRONG_SIDE
# on the wire; re-typed by BrokerSpotFeed.amend_sl_tp). Import via the
# same top-level module identity the adapter uses so isinstance matches.
from ctrader_broker.errors import WrongSideSLRefused  # noqa: E402

logger = logging.getLogger(__name__)

# Card d23d3180 (council-required): a pending_slice whose close event never
# arrives must not strand the position forever (re-dispatch blocked, SL
# never amended). Bounded age-out with a loud CRITICAL log — the rung is
# NOT marked fired, so the normal retry flow re-drives it (reconcile_volumes
# corrects remaining_volume against the broker if the slice did land).
LADDER_PENDING_SLICE_TIMEOUT_S = 300.0

# Card 1bd53508 (council-amended self-heal): a ladder state whose position
# is ABSENT from a FULL-COVERAGE broker positions snapshot is dropped only
# after it has been absent this long (closed-at-broker positions never
# reappear — but a coverage-doubt read must not nuke live state, so the
# drop requires (a) full coverage AND (b) a minutes-scale absence bound).
LADDER_ABSENT_DROP_BOUND_S = 600.0

# Card 1bd53508 R1(b): two consecutive unchanged-over-age reads must SPAN
# at least this many seconds before a stale pending leg is cleared and the
# rung re-armed (one re-send per leg; a re_send leg that ages out again is
# hard-capped fail-closed).
LADDER_PENDING_RESEND_SPAN_S = 30.0

# Card 0afb8779 (council R2 ENDORSED): a wrong-side SL amend refusal is a
# PRICE-SIDE condition — the SL level only becomes permissible when a FRESH
# ref price crosses to the permitted side (short: ref <= sl; long:
# ref >= sl). Retrying every tick spams ~115 ERROR lines/20min against a
# static refusal. Back-off contract:
#   - pending_amend stays ARMED (never cleared on refusal);
#   - last_amend_refused_ts persists inside the pending_amend dict
#     (restart-idempotent: a restored fresh-enough ts honors the gate);
#   - retry resumes when a FRESH tick's ref price permits the level, or
#     after AMEND_REFUSED_BACKOFF_S; tick freshness uses the injected
#     tick_ts_fn (stale/absent feed → fall back to the timer alone);
#   - non-price refusals keep the existing fail-loud behavior.
AMEND_REFUSED_BACKOFF_S = 60.0

# Card df80b01b: the broker service refuses an amend whose new SL/TP is on
# the losing side of the CURRENT reference price. Sending anyway produced a
# per-tick untyped-rejection ERROR storm (17k+ lines live, 2026-12-04) and
# starved the tick callbacks (backpressure drops): each send blocks the
# callback for a synchronous IPC round trip. Gate BEFORE sending, and
# surrender after N consecutive broker rejections — a refusal never moved
# protection, so surrendering keeps the last accepted SL/TP in force.
AMEND_REJECT_SURRENDER_N = 3
#: A tick older than this is STALE for the permitted-side check — a stale
#: feed must not authorize a retry off a possibly-moved price; the timer
#: path governs instead.
AMEND_REFUSED_TICK_FRESH_S = 5.0

# Card 1e954c2e (far-TP gate A): per-trade E1+E2+E3 gate. A DEFERRED
# (not-yet-granted) position is rechecked against broker truth at most
# once per this many seconds (amortized per-tick recheck — the row reader
# is a blocking reconcile IPC round trip; do not spend one per tick per
# deferred position). Promotion needs TWO consecutive clean E2 reads; any
# unknown/mismatching read resets the streak, so a single transient empty
# read NEVER promotes.
LADDER_GATE_RECHECK_MIN_INTERVAL_S = 5.0
LADDER_GATE_PROMOTE_READS = 2

# ── Config ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LadderRung:
    """One ladder rung. ``close_pct`` is a fraction of the ORIGINAL
    position volume; ``sl_r`` is the ABSOLUTE R level the SL moves to
    after this rung fires (design L2: rung1 SL→entry = 0.0R, rung2
    SL→rung1 level = +0.5R)."""

    trigger_r: float
    close_pct: float
    sl_r: float


@dataclass(frozen=True)
class LadderConfig:
    """Variant-cell ladder configuration (design §2.2 — per-cell tunable)."""

    name: str
    rungs: tuple[LadderRung, ...]
    far_tp_r: float  # broker TP placed at entry at this R level (P1: ONE TP)
    min_lot: float = 0.01
    spread_max: float = float("inf")  # skip-and-retry when spread exceeds this
    merge_small_slices: bool = True  # design default: merge sub-lot slices
    enabled: bool = True

    def __post_init__(self):
        if self.enabled and not self.rungs:
            raise ValueError("ladder config with enabled=True needs rungs")
        pct = sum(r.close_pct for r in self.rungs)
        if pct > 1.0 + 1e-9:
            raise ValueError(f"rung close_pct sums to {pct} > 1.0")


# Design §5.2 L2 — early rung (the only variant positive on both partitions
# under both bounds): 50% @ +0.5R → SL entry; 25% @ +1R → SL +0.5R; tail @3R.
L2_DEFAULT_CONFIG = LadderConfig(
    name="L2",
    rungs=(
        LadderRung(trigger_r=0.5, close_pct=0.50, sl_r=0.0),
        LadderRung(trigger_r=1.0, close_pct=0.25, sl_r=0.5),
    ),
    far_tp_r=3.0,
)

# Design §5.2 L1 — owner default (registered companion cell; NOT the build
# default — L2 is the card's assigned variant).
L1_OWNER_CONFIG = LadderConfig(
    name="L1",
    rungs=(
        LadderRung(trigger_r=1.0, close_pct=0.50, sl_r=0.0),
        LadderRung(trigger_r=3.0, close_pct=0.25, sl_r=1.0),
    ),
    far_tp_r=5.0,
)

# Paired variant cell (design §7): same signal stream, exit management
# diverges per arm. baseline=None → current exit geometry (TP=1R full
# position + F1 ratchet family) untouched.
PAIRED_CELL_L2 = {
    "cell": "V-L2",
    "baseline": None,
    "variant": L2_DEFAULT_CONFIG,
    "gate": {"min_trades": 30, "min_delta_r": 0.10},
}


# ── Price / R geometry ─────────────────────────────────────────────────────


def price_at_r(entry_price: float, risk_dist: float, side: str, r: float) -> float:
    """Price at ``r`` R-units from entry. ``risk_dist`` = |entry − SL| in
    price units (positive). ``side`` is ``"long"``/``"short"``."""
    if risk_dist <= 0:
        raise ValueError(f"risk_dist must be positive, got {risk_dist}")
    if side == "long":
        return entry_price + r * risk_dist
    if side == "short":
        return entry_price - r * risk_dist
    raise ValueError(f"side must be long/short, got {side!r}")


def unrealized_r(
    entry_price: float,
    risk_dist: float,
    side: str,
    fillable_price: float,
) -> float:
    """Unrealized R evaluated on the FILLABLE side (design §8.2: rung
    triggers evaluate bid for long / ask for short, never mid)."""
    if risk_dist <= 0:
        raise ValueError(f"risk_dist must be positive, got {risk_dist}")
    delta = (fillable_price - entry_price) if side == "long" else (
        entry_price - fillable_price
    )
    return delta / risk_dist


def round_slice_volume(raw_volume: float, min_lot: float) -> float:
    """Round a raw slice volume DOWN to whole min-lot steps (design §2.4)."""
    if min_lot <= 0:
        raise ValueError(f"min_lot must be positive, got {min_lot}")
    return math.floor(round(raw_volume / min_lot, 9)) * min_lot


# ── Close classifier (§4.2 — the blocking seam) ────────────────────────────

CLOSE_PARTIAL = "partial"
CLOSE_TERMINAL = "terminal"
CLOSE_UNKNOWN_VOLUME = "unknown_volume"


def classify_close(
    close_volume: float | None,
    position_volume: float,
    *,
    epsilon: float = 1e-9,
) -> str:
    """Classify a close event by executed volume vs (remaining) position volume.

    Returns ``CLOSE_PARTIAL`` when a positive close volume is strictly less
    than the position volume; ``CLOSE_TERMINAL`` when it covers (or exceeds)
    the position; ``CLOSE_UNKNOWN_VOLUME`` when the close event carries no
    usable volume (live broker wire exposes none — the caller then consults
    the ladder's pending-slice ledger before falling back to terminal).
    """
    if position_volume <= 0:
        return CLOSE_UNKNOWN_VOLUME
    if close_volume is None or close_volume <= 0:
        return CLOSE_UNKNOWN_VOLUME
    if close_volume < position_volume - epsilon:
        return CLOSE_PARTIAL
    return CLOSE_TERMINAL


# ── State + evaluation ─────────────────────────────────────────────────────


@dataclass
class LadderState:
    """Per-position ladder state (design §2.3: rungs_fired mirrors the
    tp_levels_fired idempotency pattern; the SL leg is tracked separately
    so a close-confirmed/amend-pending position resumes cleanly)."""

    position_id: str
    entry_price: float
    risk_dist: float
    side: str
    original_volume: float
    remaining_volume: float
    # Strategy-owned target in R; None keeps legacy config geometry.
    target_r: float | None = None
    # Card d23d3180: broker symbol captured at registration so slice
    # closes can carry it to the relay IPC; None on old-schema restores
    # (closer falls back to one read-only positions() lookup).
    symbol: str | None = None
    rungs_fired: set[int] = field(default_factory=set)
    sl_r: float | None = None  # current broker SL level, in R
    pending_slice: dict | None = None  # slice sent, close event not yet seen
    pending_amend: dict | None = None  # slice confirmed, amend outstanding
    carried_pct: float = 0.0  # merged forward from skipped sub-lot slices
    rung_actions: list[dict] = field(default_factory=list)
    # Card 1bd53508 R1(a): wall-clock ts the position was FIRST seen absent
    # from a full-coverage broker snapshot (None = currently present).
    # Persisted so absence tracking is idempotent across restarts.
    first_absent_ts: float | None = None
    # Consecutive full-coverage absent reads.  A first absence suspends the
    # tick drive (so a failed pending close cannot be re-sent); the second
    # terminalizes the restored state.  This is deliberately separate from
    # first_absent_ts: the old minutes-scale timer allowed per-tick retries.
    absent_reconcile_reads: int = 0
    # Card 1bd53508 R1(b): rung indexes whose pending leg was cleared via
    # the age-out + unchanged-truth path. The re-sent leg for such a rung
    # is tagged re_send=True / source='age_out_verified' and may NEVER be
    # cleared again (one re-send per leg, hard cap).
    re_send_rungs: set[int] = field(default_factory=set)
    # Card 1e954c2e (far-TP gate A): per-trade E1+E2+E3 evidence gate.
    # False = fail-closed DEFERRED — the tick drive skips the rung/SL
    # machinery for this position entirely until the E2 recheck promotes
    # it (two consecutive clean broker-truth reads). Default True keeps
    # every pre-gate caller (register() without gate evidence, old
    # persisted snapshots) byte-identical in behavior.
    ladder_managed: bool = True
    # Consecutive clean E2 recheck reads (promotion counter; reset by any
    # unknown/mismatching read).
    gate_e2_clean_reads: int = 0
    # Last E2 recheck wall-clock stamp (amortization only; transient —
    # not persisted, a restore rechecks immediately on its first tick).
    last_gate_recheck_ts: float | None = None
    # Rung attribution ledger (card 42c968e7 phase 2d, AC3): one row per
    # CONFIRMED rung action — {rung, r_multiple, volume_closed,
    # sl_before_r, sl_after_r, ts}. Rides on the terminal tft_trade_v1 row.
    # P0 2026-12-13 (unit reconcile): volume UNIT PROVENANCE for
    # remaining_volume/pending volumes — 'lots' once proven, None for
    # legacy snapshots written in raw units (mixed-unit incident
    # 2026-12-13 22:11Z). Fail-closed: None never drives reconcile math.
    volume_unit: str | None = None


@dataclass(frozen=True)
class LadderOrder:
    """A slice-close order the controller wants executed (rung i, 1-based
    ``rung_index``; close_reason feeds the partial-close telemetry)."""

    kind: str  # "slice"
    position_id: str
    volume: float
    rung_index: int
    close_reason: str  # f"ladder_rung_{n}"
    sl_target: float
    far_tp: float


def evaluate_rung(
    config: LadderConfig,
    state: LadderState,
    bid: float,
    ask: float,
) -> LadderOrder | None:
    """Evaluate the lowest unfired rung for one position against fillable
    side prices. Pure decision function — no IO, no mutation; the caller
    confirms execution via ``mark_slice_sent``/``on_close_event``.

    Returns a :class:`LadderOrder` to execute, or ``None`` (no rung
    reached / spread skip / sub-lot slice merged forward / tail only).
    """
    fillable = bid if state.side == "long" else ask
    spread = ask - bid
    if state.remaining_volume <= 0:
        return None
    if spread > config.spread_max:
        logger.info(
            "ladder: %s spread %.5f > max %.5f — deferring rung check",
            state.position_id, spread, config.spread_max,
        )
        return None

    for idx, rung in enumerate(config.rungs):
        if idx in state.rungs_fired:
            continue
        r = unrealized_r(state.entry_price, state.risk_dist, state.side, fillable)
        target_r = state.target_r if state.target_r is not None else config.far_tp_r
        if rung.trigger_r > target_r + 1e-9:
            return None  # steps beyond the strategy-owned TP are never armed
        if r < rung.trigger_r:
            return None  # rungs are ordered; lower unfired rung not reached

        # Effective close fraction: this rung's pct + anything merged
        # forward from earlier sub-lot slices (design §2.4 merge default).
        # At the strategy-owned target the broker TP closes the whole remainder.
        effective_pct = (1.0 if rung.trigger_r >= target_r - 1e-9
                         else min(1.0, rung.close_pct + state.carried_pct))
        raw = state.original_volume * effective_pct
        slice_vol = round_slice_volume(min(raw, state.remaining_volume), config.min_lot)

        if slice_vol < config.min_lot:
            if idx < len(config.rungs) - 1 and config.merge_small_slices:
                # merge into the next rung, keep percentages honest
                state.carried_pct += rung.close_pct
                state.rungs_fired.add(idx)  # consumed without a slice
                logger.info(
                    "ladder: %s rung %d slice %s < min lot — merged forward",
                    state.position_id, idx + 1, slice_vol,
                )
                continue
            if idx == len(config.rungs) - 1:
                # final rung: min_lot_guard — close the FULL remainder
                slice_vol = state.remaining_volume
            else:
                return None

        return LadderOrder(
            kind="slice",
            position_id=state.position_id,
            volume=slice_vol,
            rung_index=idx,
            close_reason=f"ladder_rung_{idx + 1}",
            sl_target=price_at_r(
                state.entry_price, state.risk_dist, state.side, rung.sl_r
            ),
            far_tp=price_at_r(
                state.entry_price, state.risk_dist, state.side, target_r
            ),
        )
    return None


# ── Shadow reach gate (§6 — logs, never gates) ─────────────────────────────


class ReachGateShadow:
    """Shadow-mode reach gate: per-entry would-take/would-skip observation.

    Owner rule (§6): trades are taken expecting ≥2R; the gate's job in
    shadow mode is ONLY to record the verdict it WOULD have made, so the
    RSI2-14 pipeline can later calibrate and convert it. ``verdict`` NEVER
    blocks an entry (full-force ruling resolution, design §6.5).
    """

    def __init__(self, *, rung_r: float = 2.0, expected_r_bar: float = 0.10,
                 sink: Callable[[dict], None] | None = None):
        self.rung_r = rung_r
        self.expected_r_bar = expected_r_bar
        self._sink = sink
        self._rows: list[dict] = []

    def observe_entry(self, features: dict, calibrated_reach_p: float | None) -> str:
        """Record one shadow verdict. Returns the verdict string for
        telemetry; callers must NOT branch on it."""
        if calibrated_reach_p is None:
            verdict = "shadow_no_model"
        elif calibrated_reach_p * self.rung_r >= self.expected_r_bar:
            verdict = "would_take"
        else:
            verdict = "would_skip"
        row = {
            "features": dict(features),
            "calibrated_reach_p": calibrated_reach_p,
            "verdict": verdict,
            "shadow": True,
        }
        self._rows.append(row)
        if self._sink is not None:
            try:
                self._sink(row)
            except Exception:  # noqa: BLE001 — telemetry must not gate
                logger.exception("reach-gate sink write failed (non-fatal)")
        return verdict

    @property
    def rows(self) -> list[dict]:
        return list(self._rows)

    def summary(self) -> dict:
        takes = sum(1 for r in self._rows if r["verdict"] == "would_take")
        skips = sum(1 for r in self._rows if r["verdict"] == "would_skip")
        return {"n": len(self._rows), "would_take": takes, "would_skip": skips,
                "shadow": True}


# ── Controller (executor-injected; engine wires brokers at certification) ──


class LadderController:
    """Owns per-position ladder state and drives slice closes + SL amends.

    Executors are injected callables so this module stays broker-agnostic
    and unit-testable:
      * ``slice_closer(position_id, volume) -> bool`` — broker IPC partial
        close (P2/P3; live-verified primitive);
      * ``sl_amender(position_id, sl, tp) -> bool`` — broker amend (P4/P5).
    """

    def __init__(
        self,
        config: LadderConfig,
        slice_closer: Callable[[str, float, str | None], bool] | None,
        sl_amender: Callable[[str, float, float], bool] | None,
        *,
        telemetry: Callable[[dict], None] | None = None,
        persist_hook: Callable[[], None] | None = None,
        positions_accessor: Callable[[str], float | None] | None = None,
        # Card 1bd53508: injectable wall clock (tests simulate the two-read
        # unchanged span and the age-out without sleeps).
        time_fn: Callable[[], float] | None = None,
        tick_ts_fn: Callable[[], float | None] | None = None,
        # Card 1e954c2e (far-TP gate A): broker-truth row reader,
        # ``position_id -> reconcile_positions row dict | None``. ``None``
        # return (or a raise) means E2-unknown and is fail-closed: a
        # DEFERRED position stays deferred (the streak resets).
        gate_row_reader: Callable[[str], dict | None] | None = None,
    ):
        self.config = config
        self._time_fn = time_fn or time.time
        self._slice_closer = slice_closer
        self._sl_amender = sl_amender
        # Card df80b01b: INFO-once bookkeeping for the pre-send amend gate.
        self._amend_gate_logged: set[tuple[str, float]] = set()
        # Card 68254338 (Phase 5a, council-bound): read-only volume-truth
        # accessor, ``position_id -> live volume | None``. ``None`` return
        # (or a raise) means "feed not operational / reconcile unavailable"
        # and is treated fail-closed: NO fill confirmation, NO re-send.
        self._positions_accessor = positions_accessor
        # d23d3180: the closer may still be the legacy 2-arg signature
        # (position_id, volume). Detect once; legacy closers are called
        # without the symbol argument.
        self._closer_takes_symbol = True
        try:
            import inspect
            n_params = len(
                [
                    p
                    for p in inspect.signature(slice_closer).parameters.values()
                    if p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
            ) if slice_closer is not None else 0
            self._closer_takes_symbol = n_params >= 3
        except (TypeError, ValueError):
            pass
        self._telemetry = telemetry or (lambda row: None)
        self._persist_hook = persist_hook
        self._states: dict[str, LadderState] = {}
        # RLock (Rin M2 follow-up): _persist() runs while the lock is held
        # (resolve_close/reconcile_volumes) and re-enters via snapshot().
        self._lock = threading.RLock()
        # d23d3180: rate-limit the 'slice close FAILED' CRITICAL — one per
        # (position, rung) per this many seconds, so a fail-closed retry
        # loop at 1 s cadence cannot spam ops channels.
        self._slice_fail_log_ts: dict[tuple[str, int], float] = {}
        # Card 68254338: one-shot needs_verification decision logging per
        # (position, rung) — no CRITICAL spam on the fail-closed stay-pending
        # loop.
        self._needs_verification_logged: set[tuple[str, int]] = set()
        # card 0afb8779: injectable clock + tick-freshness source (no sleeps
        # in tests; the timer path and the fresh-ref path are both driven).
        self._time_fn = time_fn or time.time
        self._tick_ts_fn = tick_ts_fn
        # Card 1e954c2e: E2 recheck reader + one-shot DEFERRED log dedupe
        # per (position, reason) — the fail-closed stay-deferred loop must
        # not spam ops channels per tick.
        self._gate_row_reader = gate_row_reader
        self._gate_deferred_logged: set[tuple[str, str]] = set()
        # P0 2026-12-13 (unit reconcile): one-shot WARNING dedupe for
        # unit-unproven states — the fail-closed reconcile deferral must
        # not spam per reconcile pass.
        self._unit_unproven_logged: set[str] = set()
        # Card ee800b5a: cancelled slice-close legs — (position_id, rung)
        # legs whose position was recorded closed broker-side EXTERNALLY.
        # A cancelled leg must never produce a close_position call (the
        # broker would fail it 'position not found' and the fail-closed
        # retry path would raise a wasted 'LADDER slice close FAILED'
        # CRITICAL). Timestamps ride alongside for bounded retention.
        self._cancelled_slice_legs: set[tuple[str, int]] = set()
        self._cancelled_slice_leg_ts: dict[tuple[str, int], float] = {}
        LADDER_CANCELLED_LEG_RETENTION_S = 3600.0
        self._cancelled_leg_retention_s = LADDER_CANCELLED_LEG_RETENTION_S

    def _log_gate_deferred(self, state: LadderState, reason: str) -> None:
        """Card 1e954c2e: LOUD-once DEFERRED log per (position, reason);
        DEBUG afterwards. Never raises into the drive."""
        key = (state.position_id, reason)
        if key in self._gate_deferred_logged:
            logger.debug(
                "ladder gate: DEFERRED pid=%s reason=%s (repeat suppressed)",
                state.position_id, reason,
            )
            return
        self._gate_deferred_logged.add(key)
        logger.warning(
            "ladder gate: DEFERRED pid=%s reason=%s (fail-closed: tracked, "
            "not managed — no slices, no SL amends until E2 clears)",
            state.position_id, reason,
        )
        self._telemetry({
            "event": "ladder_gate_deferred",
            "position_id": state.position_id,
            "reason": reason,
        })

    def _gate_recheck_locked(self, state: LadderState) -> None:
        """Card 1e954c2e: amortized E2 recheck for a DEFERRED position.

        Promotion: TWO consecutive clean E2 reads — reconcile row present
        for the pid, symbol resolved (not a ``SYMBOL_<id>`` placeholder),
        broker TP within ``0.5 × risk_dist`` of far_tp — observed across
        rechecks. ANY unknown read (empty read, missing row, placeholder,
        non-numeric TP) or a mismatching TP resets the streak, so a single
        transient empty read never promotes. Caller holds ``self._lock``.
        """
        now = self._time_fn()
        last = state.last_gate_recheck_ts
        if last is not None and (now - float(last)) < LADDER_GATE_RECHECK_MIN_INTERVAL_S:
            return  # amortized: at most one IPC round trip per window
        state.last_gate_recheck_ts = now
        row = None
        if self._gate_row_reader is not None:
            try:
                row = self._gate_row_reader(state.position_id)
            except Exception:  # noqa: BLE001 — feed down ⇒ fail-closed
                logger.warning(
                    "ladder gate: E2 recheck read raised for %s (fail-closed)",
                    state.position_id,
                )
                row = None
        if not isinstance(row, dict):
            state.gate_e2_clean_reads = 0
            self._log_gate_deferred(state, "e2_unknown_recheck")
            return
        symbol = row.get("symbol")
        if symbol is not None and str(symbol).startswith("SYMBOL_"):
            # a1407a58: placeholder rows carry no usable per-symbol truth;
            # Option B stays PAPER-ONLY — this gate is per-trade (Option A).
            state.gate_e2_clean_reads = 0
            self._log_gate_deferred(state, "e2_placeholder_row")
            return
        far_tp = price_at_r(
            state.entry_price, state.risk_dist, state.side,
            state.target_r if state.target_r is not None else self.config.far_tp_r
        )
        tolerance = 0.5 * state.risk_dist
        tp_raw = row.get("take_profit")
        try:
            broker_tp = float(str(tp_raw).strip()) if tp_raw is not None else None
        except (TypeError, ValueError):
            state.gate_e2_clean_reads = 0
            self._log_gate_deferred(state, "e2_non_numeric_tp")
            return
        if broker_tp is None or abs(broker_tp - far_tp) > tolerance:
            state.gate_e2_clean_reads = 0
            self._log_gate_deferred(state, "e2_mismatch_recheck")
            return
        state.gate_e2_clean_reads += 1
        if state.gate_e2_clean_reads >= LADDER_GATE_PROMOTE_READS:
            state.ladder_managed = True
            state.gate_e2_clean_reads = 0
            self._persist()
            logger.info(
                "ladder gate: GRANTED pid=%s far_tp=%.5f broker_tp=%.5f "
                "(two consecutive clean E2 reads — ladder management active)",
                state.position_id, far_tp, broker_tp,
            )
            self._telemetry({
                "event": "ladder_gate_granted",
                "position_id": state.position_id,
                "far_tp": far_tp,
                "broker_tp": broker_tp,
            })
        else:
            logger.info(
                "ladder gate: clean E2 recheck read %d/%d for %s "
                "(broker_tp=%.5f) — still DEFERRED until the streak holds",
                state.gate_e2_clean_reads, LADDER_GATE_PROMOTE_READS,
                state.position_id, broker_tp,
            )

    def _log_slice_send_failed(self, state: LadderState, order: "LadderOrder") -> None:
        now = time.monotonic()
        key = (state.position_id, order.rung_index)
        last = self._slice_fail_log_ts.get(key, 0.0)
        if now - last < 30.0:
            logger.debug(
                "LADDER slice close FAILED (suppressed repeat) for %s rung %d",
                state.position_id, order.rung_index + 1,
            )
            return
        self._slice_fail_log_ts[key] = now
        logger.critical(
            "LADDER slice close FAILED for %s rung %d volume %.4f — "
            "will retry next tick; SL untouched (fail-closed)",
            state.position_id, order.rung_index + 1, order.volume,
        )

    def _log_needs_verification(
        self, state: LadderState, pending: dict, live_vol: float | None
    ) -> None:
        """Card 68254338: log the needs_verification decision ONCE per
        (position, rung). The decision is volume-truth governed and NEVER
        authorizes a re-send: unchanged volume keeps the leg pending (the
        accepted close order may still execute); no volume truth at all
        stays pending fail-closed."""
        key = (state.position_id, pending["rung_index"])
        if key in self._needs_verification_logged:
            logger.debug(
                "ladder %s: pending rung %d slice still needs_verification "
                "(no re-send; volume truth: %s)",
                state.position_id, pending["rung_index"] + 1,
                "unavailable" if live_vol is None else f"{live_vol:.4f}",
            )
            return
        self._needs_verification_logged.add(key)
        logger.critical(
            "LADDER %s: pending slice rung %d (%.4f) needs_verification — "
            "aged out without confirmation; volume truth %s; NO re-send "
            "authorized (fail-closed: unchanged volume keeps the accepted "
            "close order pending)",
            state.position_id, pending["rung_index"] + 1, pending["volume"],
            "unavailable" if live_vol is None
            else f"shows {live_vol:.4f} (slice not filled)",
        )
        self._telemetry({
            "event": "pending_slice_needs_verification",
            "position_id": state.position_id,
            "rung": pending["rung_index"] + 1,
            "volume": pending["volume"],
            "live_volume": live_vol,
            "re_send": False,
        })

    def _amend_ref_price_permits(
        self, state: "LadderState", sl: float, bid: float, ask: float
    ) -> bool:
        """Card 0afb8779: does a FRESH ref price sit on the PERMITTED side
        of the refused SL level? (short: ref <= sl; long: ref >= sl — the
        protective side the broker gate demands). Freshness comes from the
        injected ``tick_ts_fn`` (epoch seconds of the latest dispatched
        tick); a stale or absent feed returns False so the back-off TIMER
        alone governs — a possibly-moved stale price never authorizes a
        retry."""
        if self._tick_ts_fn is not None:
            ts = self._tick_ts_fn()
            if ts is None or (self._time_fn() - float(ts)) > AMEND_REFUSED_TICK_FRESH_S:
                return False
        ref = bid if state.side == "long" else ask
        return ref <= sl if state.side == "short" else ref >= sl

    def _amend_prices_valid(
        self, state: "LadderState", sl: float, tp: float | None,
        bid: float, ask: float,
    ) -> bool:
        """Card df80b01b: exact mirror of the broker-side protective-side
        gate (broker_order_state._protective): buy → SL < ref, TP > ref;
        sell → SL > ref, TP < ref; ref = bid for long, ask for short (the
        same conservative side BrokerSpotFeed.amend_sl_tp resolves).
        A ``None`` price is skipped (the adapter sends only present sides).
        NOTE: the engine has no symbol minimum-stop-distance input; the
        broker's own distance refusal (if any) is absorbed by the
        surrender cap below, never a per-tick retry."""
        ref = bid if state.side == "long" else ask
        if not ref or ref <= 0.0:
            return False
        ok_sl = sl < ref if state.side == "long" else sl > ref
        if not ok_sl:
            return False
        if tp is not None:
            ok_tp = tp > ref if state.side == "long" else tp < ref
            if not ok_tp:
                return False
        return True

    def _log_amend_gate_hold(self, state: "LadderState", amend: dict) -> None:
        """Card df80b01b: INFO once per position+sl (rung) while the gate
        holds the amend; DEBUG afterwards. NO broker send, NO refusal."""
        sl = float(amend["sl"])
        key = (state.position_id, sl)
        if key in self._amend_gate_logged:
            logger.debug(
                "ladder %s: amend gated — new SL/TP invalid vs current ref "
                "price (sl=%.5f) — holding (no send)",
                state.position_id, sl,
            )
            return
        self._amend_gate_logged.add(key)
        logger.info(
            "ladder %s: amend gated — new SL/TP invalid vs current ref "
            "price (sl=%.5f, side=%s) — holding until price permits "
            "(no send, no broker refusal)",
            state.position_id, sl, state.side,
        )

    def _log_amend_backoff(self, state: "LadderState", amend: dict, now: float) -> None:
        """Card 0afb8779: INFO at most ONCE per back-off window."""
        logged_ts = float(amend.get("backoff_log_ts") or 0.0)
        if logged_ts and (now - logged_ts) < AMEND_REFUSED_BACKOFF_S:
            logger.debug(
                "ladder %s: wrong-side amend back-off holding "
                "(sl=%.5f, %.1fs since refusal)",
                state.position_id, amend["sl"], now - logged_ts,
            )
            return
        amend["backoff_log_ts"] = now
        logger.info(
            "ladder %s: amend armed, wrong-side refusal — holding until "
            "price permits (sl=%.5f, back-off %.0fs)",
            state.position_id, amend["sl"], AMEND_REFUSED_BACKOFF_S,
        )

    def _persist(self):
        """Best-effort state snapshot for restart idempotency (phase 2d,
        safety-b): never raises into the trading path."""
        if self._persist_hook is None:
            return
        try:
            self._persist_hook()
        except Exception:  # noqa: BLE001 — persistence must not gate trading
            logger.exception("ladder state persist failed (non-fatal)")

    # ── registration ──
    def register(self, position_id: str, entry_price: float, risk_dist: float,
                 side: str, volume: float,
                 symbol: str | None = None,
                 ladder_managed: bool = True,
                 gate_e2_clean_reads: int = 0,
                 target_r: float | None = None) -> LadderState:
        side = side.lower()
        if side not in ("long", "short"):
            raise ValueError(f"side must be long/short, got {side!r}")
        state = LadderState(
            position_id=str(position_id),
            entry_price=float(entry_price),
            risk_dist=float(risk_dist),
            side=side,
            original_volume=float(volume),
            remaining_volume=float(volume),
            target_r=float(target_r) if target_r is not None else None,
            # P0 2026-12-13: fresh registrations come from the lots-proven
            # broker feed — proven at birth.
            volume_unit="lots",
            symbol=str(symbol) if symbol else None,
            ladder_managed=bool(ladder_managed),
            gate_e2_clean_reads=int(gate_e2_clean_reads),
        )
        with self._lock:
            self._states[str(position_id)] = state
        self._persist()
        return state

    def is_managed(self, position_id: str) -> bool:
        return str(position_id) in self._states

    def state(self, position_id: str) -> LadderState | None:
        return self._states.get(str(position_id))

    def managed_ids(self) -> list[str]:
        return list(self._states)

    # ── restart idempotency (phase 2d, safety-b) ──────────────────────
    def snapshot(self) -> list[dict]:
        """JSON-serializable snapshot of all managed ladder states."""
        with self._lock:
            out = []
            for s in self._states.values():
                out.append({
                    "position_id": s.position_id,
                    "entry_price": s.entry_price,
                    "risk_dist": s.risk_dist,
                    "side": s.side,
                    "original_volume": s.original_volume,
                    "remaining_volume": s.remaining_volume,
                    "target_r": s.target_r,
                    # P0 2026-12-13: unit provenance rides every snapshot;
                    # absent key on restore = legacy/unknown (fail-closed).
                    "volume_unit": s.volume_unit,
                    "symbol": s.symbol,
                    "rungs_fired": sorted(s.rungs_fired),
                    "sl_r": s.sl_r,
                    "carried_pct": s.carried_pct,
                    "rung_actions": list(s.rung_actions),
                    # Rin M2: in-flight legs ride the snapshot so a restart
                    # between send and fill-confirm cannot re-fire the rung
                    # or drop its SL tighten.
                    "pending_slice": dict(s.pending_slice) if s.pending_slice else None,
                    "pending_amend": dict(s.pending_amend) if s.pending_amend else None,
                    # Card 1bd53508: absence tracking + re-send caps ride the
                    # snapshot so restarts are idempotent.
                    "first_absent_ts": s.first_absent_ts,
                    "absent_reconcile_reads": s.absent_reconcile_reads,
                    "re_send_rungs": sorted(s.re_send_rungs),
                    # Card 1e954c2e: gate verdict rides the snapshot so a
                    # restart is idempotent (old snapshots default True).
                    "ladder_managed": s.ladder_managed,
                    "gate_e2_clean_reads": s.gate_e2_clean_reads,
                })
            return out

    def restore(self, snapshots: list[dict], live_volumes: dict[str, float] | None = None):
        """Restore states after a roster restart. When ``live_volumes``
        carries a position with volume <= 0 it is dropped (closed while we
        were down — never resurrected). Positions absent from the dict are
        restored PROVISIONALLY on their snapshot remaining_volume and must
        be corrected via :meth:`reconcile_volumes` once the broker position
        list is available. Rungs already fired are NOT re-fired
        (idempotency incl. restart). Returns the number restored."""
        restored = 0
        with self._lock:
            for snap in snapshots or []:
                pid = str(snap.get("position_id", ""))
                if not pid:
                    continue
                live_vols = live_volumes or {}
                if pid in live_vols:
                    live_vol = float(live_vols.get(pid, 0.0) or 0.0)
                    if live_vol <= 0:
                        continue  # closed while we were down
                    remaining = live_vol
                else:
                    remaining = float(snap.get("remaining_volume", 0.0) or 0.0)
                    if remaining <= 0:
                        continue  # closed/empty — do not resurrect
                try:
                    state = LadderState(
                        position_id=pid,
                        entry_price=float(snap["entry_price"]),
                        risk_dist=float(snap["risk_dist"]),
                        side=str(snap["side"]),
                        original_volume=float(snap["original_volume"]),
                        remaining_volume=remaining,
                        target_r=(float(snap["target_r"]) if snap.get("target_r") is not None else None),
                        # d23d3180: old-schema snapshots carry no 'symbol'
                        # key → restores None (backward compatible); the
                        # executor falls back to a positions() lookup.
                        symbol=snap.get("symbol") or None,
                        rungs_fired=set(int(i) for i in snap.get("rungs_fired", [])),
                        sl_r=(
                            float(snap["sl_r"])
                            if snap.get("sl_r") is not None else None
                        ),
                        carried_pct=float(snap.get("carried_pct", 0.0) or 0.0),
                        rung_actions=list(snap.get("rung_actions", [])),
                        pending_slice=(
                            dict(snap["pending_slice"])
                            if snap.get("pending_slice") else None
                        ),
                        pending_amend=(
                            dict(snap["pending_amend"])
                            if snap.get("pending_amend") else None
                        ),
                        # Card 1bd53508: old-schema snapshots carry neither
                        # key → conservative defaults (no absence stamp, no
                        # re-send caps) — backward compatible.
                        first_absent_ts=(
                            float(snap["first_absent_ts"])
                            if snap.get("first_absent_ts") is not None else None
                        ),
                        absent_reconcile_reads=int(
                            snap.get("absent_reconcile_reads", 0) or 0
                        ),
                        re_send_rungs=set(
                            int(i) for i in snap.get("re_send_rungs", [])
                        ),
                        # Card 1e954c2e R2 (Rin F1): a PRE-GATE (legacy)
                        # snapshot missing the flag must restore DEFERRED,
                        # not GRANTED — defaulting True put deploy-transition
                        # positions into the machinery without any gate
                        # verdict (the only non-GRANTED bypass path). The
                        # amortized E2 recheck self-heals them to GRANTED
                        # after two consecutive clean broker-truth reads
                        # (the snapshot already carries entry/risk_dist).
                        ladder_managed=bool(snap.get("ladder_managed", False)),
                        gate_e2_clean_reads=int(
                            snap.get("gate_e2_clean_reads", 0) or 0
                        ),
                        # P0 2026-12-13 (unit reconcile): only an explicit
                        # 'lots' marker proves the unit. Legacy snapshots
                        # (key absent / other value) restore None → the
                        # reconcile defers fail-closed until the identity
                        # path or a proven re-adoption marks them lots.
                        volume_unit=(
                            "lots"
                            if snap.get("volume_unit") == "lots" else None
                        ),
                    )
                except (KeyError, TypeError, ValueError):
                    logger.warning(
                        "ladder restore: malformed snapshot for %s — skipped", pid
                    )
                    continue
                self._states[pid] = state
                restored += 1
        if restored:
            self._persist()
            logger.info("ladder restore: %d position(s) resumed", restored)
        return restored

    def reconcile_volumes(
        self,
        live_volumes: dict[str, float],
        *,
        full_coverage: bool = False,
    ):
        """Correct provisionally-restored states against the live broker
        position list: remaining_volume = live volume; positions gone
        broker-side are dropped (their rung actions already rode the last
        persisted snapshot). Call once after the preflight reconcile.

        Card 1bd53508 R1(a), amended for post-deploy repair: pids ABSENT from
        a full-coverage snapshot are held after the first read (the tick
        driver is suspended) and dropped on the second consecutive read. The
        first-absence timestamp and read count are persisted, so tracking is
        idempotent across restarts. On coverage doubt the state is KEPT
        (fail-closed, INFO log) — a partial read proves nothing about absence.
        """
        now = self._time_fn()
        with self._lock:
            for pid in list(self._states):
                state = self._states[pid]
                if pid not in live_volumes:
                    if full_coverage:
                        state.absent_reconcile_reads += 1
                    # Card 1bd53508 R1(a): bounded absence drop — never an
                    # immediate drop, and only under full coverage.
                    if state.first_absent_ts is None:
                        state.first_absent_ts = now
                        self._persist()
                        logger.info(
                            "ladder reconcile: %s absent from snapshot — "
                            "absence tracking started (%.0fs bound, "
                            "full_coverage=%s)",
                            pid, LADDER_ABSENT_DROP_BOUND_S, full_coverage,
                        )
                    elif full_coverage and state.absent_reconcile_reads >= 2:
                        self._states.pop(pid, None)
                        logger.info(
                            "ladder reconcile: %s absent from full-coverage "
                            "snapshot for %d consecutive reads — closed "
                            "broker-side, state dropped",
                            pid, state.absent_reconcile_reads,
                        )
                    elif not full_coverage:
                        # Coverage doubt: keep state, log INFO (rate is one
                        # call per reconcile, no spam concern).
                        logger.info(
                            "ladder reconcile: %s absent but snapshot is NOT "
                            "full coverage — state kept (fail-closed)", pid
                        )
                    continue
                live_vol = float(live_volumes.get(pid, 0.0) or 0.0)
                state.absent_reconcile_reads = 0
                state.first_absent_ts = None
                if live_vol <= 0:
                    self._states.pop(pid, None)
                    logger.info(
                        "ladder reconcile: %s closed broker-side — state dropped",
                        pid,
                    )
                elif state.volume_unit != "lots":
                    # P0 2026-12-13 (unit reconcile, incident 22:11Z):
                    # legacy/unknown-unit snapshot vs lots-proven live read.
                    # The persisted value may be RAW units (mixed per-
                    # snapshot) — any drop/confirm inference from the diff
                    # is unsafe. Fail-closed: keep the ladder pending; no
                    # external-close drop, no fired-rung attribution, no
                    # slice confirm, no volume sync. Lots adoption happens
                    # ONLY via (a) the proven identity path below (values
                    # EQUAL → the live read proves the unit) or (b) the
                    # card-C proven re-adoption / seeded restore — never by
                    # arithmetic inference.
                    if state.first_absent_ts is not None:
                        # Position is present — absence tracking resets.
                        state.first_absent_ts = None
                    if abs(live_vol - state.remaining_volume) <= 1e-9:
                        state.volume_unit = "lots"  # proven identity
                        self._unit_unproven_logged.discard(pid)
                        logger.info(
                            "ladder reconcile: %s unit-unproven state "
                            "matches live volume %.4f exactly — unit "
                            "proven lots, reconcile resumes",
                            pid, live_vol,
                        )
                    else:
                        if pid not in self._unit_unproven_logged:
                            self._unit_unproven_logged.add(pid)
                            logger.warning(
                                "ladder reconcile: %s unit-unproven state "
                                "(remaining %.4f) vs live %.4f lots — "
                                "reconcile deferred, fail-closed (state "
                                "kept pending; no external-close drop, no "
                                "slice confirm)",
                                pid, state.remaining_volume, live_vol,
                            )
                    continue
                elif abs(live_vol - state.remaining_volume) > 1e-9:
                    # d23d3180 (council-required): stale-pending clearance.
                    # If the live volume already reflects the in-flight
                    # slice leaving the position, the close event was lost
                    # — treat the slice as CONFIRMED (rung fired, amend
                    # armed, volume synced to broker) instead of stranding
                    # the pending leg forever.
                    pending = state.pending_slice
                    if (pending is not None
                            and live_vol <= (
                                state.remaining_volume
                                - float(pending["volume"]) + 1e-9
                            )):
                        # Card 68254338: route through the shared exactly-once
                        # confirmation (rung fired, amend armed, volume synced).
                        logger.critical(
                            "ladder reconcile: %s live volume %.4f already "
                            "reflects pending rung %d slice (%.4f) — close "
                            "event lost; confirming slice from broker state",
                            pid, live_vol, pending["rung_index"] + 1,
                            pending["volume"],
                        )
                        self._confirm_pending_slice(
                            state, live_vol, source="reconcile_volumes"
                        )
                    elif pending is None and live_vol < state.remaining_volume - 1e-9:
                        # Card 68254338: a volume drop >= a slice volume with
                        # NO pending_slice is FIRED-RUNG evidence — the slice
                        # landed and its close event was lost. Mark the rung
                        # fired (never re-send it) and arm its SL amend.
                        drop = state.remaining_volume - live_vol
                        rung_i = self._attribute_drop_to_rung(state, drop)
                        if rung_i is not None:
                            rung = self.config.rungs[rung_i]
                            if state.target_r is None:
                                logger.warning(
                                    "ladder reconcile: %s matched rung %d but "
                                    "stored target_r is missing — refusing "
                                    "to arm a TP amend",
                                    pid, rung_i + 1,
                                )
                                continue
                            logger.critical(
                                "ladder reconcile: %s volume drop %.4f matches "
                                "unfired rung %d slice — fired-rung evidence "
                                "(no pending leg); marking fired, NEVER re-sent",
                                pid, drop, rung_i + 1,
                            )
                            state.rungs_fired.add(rung_i)
                            state.rung_actions.append({
                                "rung": rung_i + 1,
                                "r_multiple": 0.0,
                                "volume_closed": round(drop, 6),
                                "sl_before_r": state.sl_r,
                                "sl_after_r": rung.sl_r,
                                "close_reason": f"ladder_rung_{rung_i + 1}",
                                "source": "volume_truth_no_pending",
                            })
                            state.pending_amend = {
                                "sl": price_at_r(
                                    state.entry_price, state.risk_dist,
                                    state.side, rung.sl_r,
                                ),
                                "tp": price_at_r(
                                    state.entry_price, state.risk_dist,
                                    state.side, state.target_r,
                                ),
                                "sl_r": rung.sl_r,
                            }
                            state.remaining_volume = live_vol
                            self._telemetry({
                                "event": "rung_fired_volume_truth",
                                "position_id": pid,
                                "rung": rung_i + 1,
                                "volume_closed": drop,
                                "remaining_volume": live_vol,
                            })
                        else:
                            logger.info(
                                "ladder reconcile: %s remaining %.4f → %.4f "
                                "(broker; drop %.4f matches no rung — external "
                                "close)",
                                pid, state.remaining_volume, live_vol, drop,
                            )
                            state.remaining_volume = live_vol
                    else:
                        logger.info(
                            "ladder reconcile: %s remaining %.4f → %.4f (broker)",
                            pid, state.remaining_volume, live_vol,
                        )
                        state.remaining_volume = live_vol
                else:
                    # Card 1bd53508: the position is present again — absence
                    # tracking resets (idempotent).
                    if state.first_absent_ts is not None:
                        state.first_absent_ts = None
                        self._persist()
                    logger.info(
                        "ladder reconcile: %s remaining %.4f → %.4f (broker)",
                        pid, state.remaining_volume, live_vol,
                    )
                    state.remaining_volume = live_vol
            self._persist()

    def _read_live_volume(self, state: LadderState) -> float | None:
        """Volume truth read for one position; ``None`` = unavailable
        (accessor absent, raised, or returned a non-numeric value)."""
        if self._positions_accessor is None:
            return None
        try:
            vol = self._positions_accessor(state.position_id)
        except Exception:  # noqa: BLE001 — feed down ⇒ fail-closed pending
            logger.warning(
                "ladder %s: positions accessor raised — volume truth "
                "unavailable (fail-closed: stay pending, no re-send)",
                state.position_id,
            )
            return None
        try:
            return float(vol)
        except (TypeError, ValueError):
            return None

    def _drop_externally_closed_locked(
        self, state: LadderState, *, source: str
    ) -> None:
        """Broker truth: position gone (live=0) while only a PARTIAL slice
        was pending — an external full close. Clear the pending leg, drop
        the state, and surface telemetry; never mark a rung fired and never
        arm an SL amend (RCA 2026-12-03, per-tick external-close guard).
        Caller holds ``self._lock`` (persist re-entry is safe by design)."""
        pending = state.pending_slice
        state.pending_slice = None  # the leg can never fill: position gone
        if pending is not None:
            # Card ee800b5a: CANCEL the in-flight pending slice close in
            # the SAME tick the state drops — a cancelled leg can never
            # reach the slice closer (no wasted close_position IPC for a
            # position broker-truth says is already gone).
            self._cancel_slice_leg_locked(
                state.position_id, int(pending["rung_index"]),
                float(pending["volume"]), source=source,
            )
        self._states.pop(state.position_id, None)
        self._persist()
        self._telemetry({
            "event": "external_full_close_volume_truth",
            "position_id": state.position_id,
            "live_volume": 0.0,
            "pending_slice_volume": (
                float(pending["volume"]) if pending else None
            ),
            "pending_rung": (
                pending["rung_index"] + 1 if pending else None
            ),
            "remaining_volume": state.remaining_volume,
            "source": source,
        })
        logger.critical(
            "ladder %s: live volume 0.0000 with PARTIAL pending rung %s "
            "slice (%.4f of %.4f remaining) — position closed broker-side "
            "externally; NO rung fired, NO amend armed, ladder state dropped",
            state.position_id,
            (pending["rung_index"] + 1) if pending else "?",
            float(pending["volume"]) if pending else 0.0,
            state.remaining_volume,
        )

    def _cancel_slice_leg_locked(
        self, position_id: str, rung_index: int, volume: float, *,
        source: str,
    ) -> None:
        """Card ee800b5a: register a (position, rung) slice-close leg as
        CANCELLED — the position was recorded closed broker-side (external
        full close), so the in-flight close must never be sent (or re-sent)
        against it: zero close_position calls for a position the ladder
        itself recorded as closed. Bounded retention so the registry cannot
        grow without limit. Caller holds ``self._lock``."""
        now = self._time_fn()
        key = (str(position_id), int(rung_index))
        # Prune expired entries (bounded registry).
        for stale in [k for k, ts in self._cancelled_slice_leg_ts.items()
                      if (now - ts) > self._cancelled_leg_retention_s]:
            self._cancelled_slice_legs.discard(stale)
            self._cancelled_slice_leg_ts.pop(stale, None)
        self._cancelled_slice_legs.add(key)
        self._cancelled_slice_leg_ts[key] = now
        logger.info(
            "ladder %s: pending rung %d slice close (%.4f) CANCELLED — "
            "position closed broker-side externally; no close_position "
            "will be issued for it (%s)",
            position_id, rung_index + 1, volume, source,
        )
        self._telemetry({
            "event": "pending_slice_close_cancelled",
            "position_id": position_id,
            "rung": rung_index + 1,
            "volume": volume,
            "source": source,
        })

    def _slice_leg_cancelled(self, position_id: str, rung_index: int) -> bool:
        """Card ee800b5a: is this (position, rung) leg cancelled? Prunes
        expired entries first. NOT holding the lock — set ops are atomic
        enough for this read (worst case a one-tick-late expiry)."""
        key = (str(position_id), int(rung_index))
        if key not in self._cancelled_slice_legs:
            return False
        ts = self._cancelled_slice_leg_ts.get(key)
        if ts is not None and (self._time_fn() - ts) > self._cancelled_leg_retention_s:
            self._cancelled_slice_legs.discard(key)
            self._cancelled_slice_leg_ts.pop(key, None)
            return False
        return True

    def _confirm_pending_slice(
        self, state: LadderState, live_vol: float | None, *, source: str
    ) -> str:
        """Resolve the in-flight pending slice as a CONFIRMED close from
        volume truth (card 68254338). Marks the rung fired, syncs the
        remaining volume, and arms the SL amend — EXACTLY ONCE (clearing
        ``pending_slice`` is the idempotency latch). Returns the verdict
        kind (CLOSE_PARTIAL / CLOSE_TERMINAL)."""
        pending = state.pending_slice
        if pending is None:  # already resolved — never double-fire
            return CLOSE_PARTIAL
        state.pending_slice = None
        state.rungs_fired.add(pending["rung_index"])
        if live_vol is not None and live_vol > 0:
            state.remaining_volume = live_vol
        else:
            state.remaining_volume = max(
                0.0, state.remaining_volume - float(pending["volume"])
            )
        # SAFETY (a): the rung is FILLED (volume truth seen) — only now is
        # the SL amend armed.
        state.pending_amend = {
            "sl": pending["sl_target"],
            "tp": pending["far_tp"],
            "sl_r": pending["sl_r"],
        }
        state.rung_actions.append({
            "rung": pending["rung_index"] + 1,
            "r_multiple": round(float(pending.get("r_at_fire") or 0.0), 4),
            "volume_closed": round(float(pending["volume"]), 6),
            "sl_before_r": state.sl_r,
            "sl_after_r": pending["sl_r"],
            "close_reason": pending["close_reason"],
            "source": source,
        })
        kind = (
            CLOSE_TERMINAL
            if state.remaining_volume <= 1e-9
            else CLOSE_PARTIAL
        )
        if kind is CLOSE_TERMINAL:
            self._states.pop(state.position_id, None)
        self._persist()
        self._telemetry({
            "event": "slice_confirmed_volume_truth",
            "position_id": state.position_id,
            "rung": pending["rung_index"] + 1,
            "slice_volume": pending["volume"],
            "remaining_volume": state.remaining_volume,
            "source": source,
        })
        # Routine volume-truth confirmation is expected reconciliation, not
        # an incident. Faults that prevent confirmation remain CRITICAL.
        logger.info(
            "ladder %s: pending rung %d slice (%.4f) CONFIRMED by volume "
            "truth (%s; live=%.4f) — rung fired, amend armed (exactly once)",
            state.position_id, pending["rung_index"] + 1, pending["volume"],
            source,
            live_vol if live_vol is not None else -1.0,
        )
        return kind

    def _attribute_drop_to_rung(self, state: LadderState, drop: float) -> int | None:
        """Match a broker volume drop (no pending_slice — card 68254338) to
        the lowest unfired rung whose slice volume explains it. Returns the
        rung index, or ``None`` when no rung matches (external/manual close
        — plain volume sync, no rung attribution)."""
        with self._lock:
            for idx, rung in enumerate(self.config.rungs):
                if idx in state.rungs_fired:
                    continue
                effective_pct = min(1.0, rung.close_pct + state.carried_pct)
                raw = state.original_volume * effective_pct
                slice_vol = round_slice_volume(
                    min(raw, state.remaining_volume), self.config.min_lot
                )
                if idx == len(self.config.rungs) - 1 and slice_vol < self.config.min_lot:
                    slice_vol = state.remaining_volume
                if slice_vol < self.config.min_lot:
                    continue  # merged-forward rung produced no slice
                if abs(slice_vol - drop) <= 1e-6:
                    return idx
                return None  # rungs are ordered; first unfired rung must match
        return None

    def rung_actions(self, position_id: str) -> list[dict]:
        """Confirmed rung attribution rows for a position (empty list when
        unmanaged/none)."""
        with self._lock:
            state = self._states.get(str(position_id))
            return list(state.rung_actions) if state else []

    # ── per-tick drive ──
    def on_tick(self, quotes: dict[str, tuple[float, float]]) -> list[LadderOrder]:
        """``quotes``: {position_id: (bid, ask)}. Fires the lowest reached
        unfired rung per position. The slice close is sent first; the rung
        is marked pending (NOT fired) until the close event confirms — the
        SL amend is queued and retried on subsequent ticks (design §2.3)."""
        fired: list[LadderOrder] = []
        with self._lock:
            states = list(self._states.values())
        for state in states:
            quote = quotes.get(state.position_id)
            if quote is None:
                continue
            order = self._drive_one(state, quote[0], quote[1])
            if order is not None:
                fired.append(order)
        return fired

    def _drive_one(self, state: LadderState, bid: float, ask: float) -> LadderOrder | None:
        # Card 201f3f93 (duplicate-dispatch fix, council Tomoe option A):
        # the lock is intentionally held across the ENTIRE drive — INCLUDING
        # the broker send. The pending_slice check→set→persist→send sequence
        # is the idempotency guarantee: driving it lock-free let two
        # overlapping ticks both pass the pending check and double-send the
        # same slice close. RLock (self._lock): the in-drive _persist →
        # snapshot() re-entry is safe by design.
        with self._lock:
            return self._drive_one_locked(state, bid, ask)

    def _drive_one_locked(
        self, state: LadderState, bid: float, ask: float
    ) -> LadderOrder | None:
        # A clean full-coverage absence is a pending terminal-close verdict,
        # not permission to keep driving a restored rung.  Hold the leg on
        # the first read; reconcile_volumes drops it on the second (or resets
        # this gate when the position reappears).
        if state.absent_reconcile_reads:
            return None
        # Card 1e954c2e (far-TP gate A): fail-closed tick enforcement — a
        # DEFERRED (not-yet-granted) position NEVER reaches the rung / SL
        # amend machinery below. The amortized E2 recheck may promote it;
        # a freshly GRANTED state drives normally on this same tick.
        if not state.ladder_managed:
            self._gate_recheck_locked(state)
            if not state.ladder_managed:
                return None
        # ── Unconfirmed slice in flight (card 68254338, Phase 5a) ──
        # Fill-confirmation authority is VOLUME TRUTH (council-bound): the
        # per-tick positions-accessor read decides between CONFIRMED close
        # (volume dropped >= slice volume → rung fired, exactly once) and
        # STAY PENDING (unchanged volume: the accepted close order may still
        # execute — re-sending would double-close). A 300s age-out NEVER
        # authorizes a re-send: it flips the leg to needs_verification and
        # fails closed (no accessor / unavailable feed ⇒ pending forever,
        # no second slice).
        if state.pending_slice is not None:
            pending = state.pending_slice
            slice_vol = float(pending["volume"])
            live = self._read_live_volume(state)
            if live is not None:
                if live <= 1e-9 and slice_vol + 1e-9 < state.remaining_volume:
                    # RCA 2026-12-03 22:07Z (acct 46877902, demo slot A):
                    # live=0 with a PARTIAL pending slice is an external
                    # FULL close (SL/TP/stop-out/manual), NOT our slice.
                    # The old unconditional confirm marked rungs fired that
                    # never executed and armed SL amends for dead positions
                    # (four stale slices "confirmed" on USDJPY positions
                    # the broker had closed hours earlier). Fail closed:
                    # drop the leg and the state, no rung, no amend.
                    self._drop_externally_closed_locked(
                        state, source="per_tick_reconcile"
                    )
                    return None
                if live <= 1e-9 or live <= state.remaining_volume - slice_vol + 1e-9:
                    # Volume truth proves the slice left the position —
                    # confirm the close (rung fired, amend armed) exactly
                    # once, even if the close event never arrives.
                    logger.info(
                        "ladder %s: per-tick volume truth %.4f reflects rung %d "
                        "slice (%.4f) — confirming close (exactly once, no "
                        "re-send)",
                        state.position_id, live, pending["rung_index"] + 1,
                        slice_vol,
                    )
                    # Confirm the slice from the CAPTURED pending dict
                    # (card 201f3f93 guard): after _confirm_pending_slice
                    # the latch is cleared — never re-read a cleared
                    # pending_slice into logic here; the captured dict is
                    # the only valid use of the in-flight leg.
                    self._confirm_pending_slice(
                        state, live, source="per_tick_reconcile"
                    )
                    if self._states.get(state.position_id) is not state:
                        return None  # terminal confirm popped the state
                    # fall through: pending_amend is now armed and is
                    # exercised by the amend branch below this tick.
                else:
                    # Volume unchanged (or a SMALL drop below the slice
                    # threshold): slice did NOT (fully) leave the position.
                    # needs_verification keeps the leg pending — NO re-send.
                    # Card 68254338 r2 (Rin L1): a small drop (0 < drop <
                    # slice volume — external partial close) still syncs
                    # remaining_volume (parity with the reconcile_volumes
                    # final-else branch). Cumulative threshold math is
                    # unaffected: later reads compare live against the
                    # SYNCED remaining, so successive small drops summing
                    # >= slice volume still confirm exactly once (the
                    # pending_slice=None latch is the idempotency gate).
                    drop = state.remaining_volume - live
                    if drop > 1e-9:
                        logger.info(
                            "ladder %s: per-tick volume truth %.4f is a small "
                            "drop (%.4f < slice %.4f) — syncing remaining "
                            "volume; pending leg stays needs_verification",
                            state.position_id, live, drop, slice_vol,
                        )
                        state.remaining_volume = live
                        self._persist()
                    # ── Card 1bd53508 R1(b), council-amended ──
                    # UNCHANGED truth past the age-out means the accepted
                    # close order never filled (volume truth would have
                    # moved). After TWO consecutive unchanged-over-age reads
                    # spanning LADDER_PENDING_RESEND_SPAN_S, clear the leg
                    # WITHOUT marking the rung fired — the rung machinery
                    # may fire fresh. The re-sent leg is tagged
                    # re_send=True / source='age_out_verified'; a re_send
                    # leg aging out again hits the HARD CAP: needs_verification,
                    # CRITICAL, never cleared. Truth unavailable ⇒ the
                    # original fail-closed branch below (unchanged).
                    if drop <= 1e-9 and self._maybe_stale_clear(
                        state, pending, live
                    ):
                        # Leg cleared — pending_slice is None and no amend
                        # is armed; fall through so evaluate_rung can fire
                        # the rung fresh THIS tick (re-send attribution is
                        # tagged at pending-leg creation below).
                        pass
                    else:
                        self._log_needs_verification(state, pending, live)
                        return None
            else:
                # No volume truth available (accessor absent / feed not
                # operational): fail-closed — the age-out NEVER authorizes
                # a re-send, it only flips the leg to needs_verification.
                sent_ts = float(pending.get("sent_ts") or 0.0)
                if sent_ts and (time.time() - sent_ts) > LADDER_PENDING_SLICE_TIMEOUT_S:
                    self._log_needs_verification(state, pending, None)
                return None
        # Outstanding SL amend first (design §2.3c: slice already closed —
        # the amend is the only outstanding leg; retry until it lands).
        if state.pending_amend is not None:
            amend = state.pending_amend
            now = self._time_fn()
            # Card df80b01b: PRE-SEND validity gate. Never send an amend the
            # broker must refuse: a refusal crosses IPC untyped (no
            # E_WRONG_SIDE error_code), logs ERROR per attempt, and the
            # synchronous send blocks this tick callback (backpressure
            # drops). INFO once per position+rung; DEBUG after.
            if not self._amend_prices_valid(
                state, float(amend["sl"]), amend.get("tp"), bid, ask
            ):
                self._log_amend_gate_hold(state, amend)
                return None
            # Card 0afb8779: wrong-side back-off gate. pending_amend stays
            # ARMED through a refusal; the retry resumes when a FRESH ref
            # price crosses to the permitted side of the SL level or the
            # back-off timer elapses (restart-idempotent: the refusal ts is
            # persisted inside the pending_amend dict).
            refused_ts = float(amend.get("last_amend_refused_ts") or 0.0)
            if refused_ts > 0.0 and not self._amend_ref_price_permits(
                state, float(amend["sl"]), bid, ask
            ):
                if (now - refused_ts) < AMEND_REFUSED_BACKOFF_S:
                    self._log_amend_backoff(state, amend, now)
                    return None
            try:
                amend_ok = False
                if self._sl_amender is not None:
                    amend_ok = bool(self._sl_amender(
                        state.position_id, amend["sl"], amend["tp"]
                    ))
            except WrongSideSLRefused as exc:
                # PRICE-SIDE refusal (typed, structured — never free-text
                # sniffing): back off, keep the amend armed. Card df80b01b:
                # also count it toward the surrender cap.
                amend["last_amend_refused_ts"] = now
                amend["reject_count"] = int(amend.get("reject_count") or 0) + 1
                self._persist()
                self._log_amend_backoff(state, amend, now)
                self._telemetry({
                    "event": "sl_amend_refused_wrong_side",
                    "position_id": state.position_id,
                    "sl": amend["sl"], "tp": amend["tp"],
                    "detail": str(exc),
                    "backoff_s": AMEND_REFUSED_BACKOFF_S,
                })
                return None
            if amend_ok:
                state.sl_r = amend["sl_r"]
                state.pending_amend = None
                self._amend_gate_logged.discard(
                    (state.position_id, float(amend["sl"]))
                )
                self._persist()
                self._telemetry({
                    "event": "sl_amend_ok", "position_id": state.position_id,
                    "sl": amend["sl"], "tp": amend["tp"],
                })
            elif self._sl_amender is not None:
                # Card df80b01b: untyped broker rejection (no E_WRONG_SIDE
                # on the wire — the live 2026-12-04 storm shape). Engage
                # the same back-off and count it; after
                # AMEND_REJECT_SURRENDER_N consecutive rejections surrender
                # the armed amend: a refusal NEVER moved protection, so the
                # last accepted SL/TP simply stay in force. This also stops
                # amends to positions already closed broker-side whose
                # close event has not surfaced yet (reconcile-absent gap).
                amend["last_amend_refused_ts"] = now
                amend["reject_count"] = int(amend.get("reject_count") or 0) + 1
                self._persist()
                if amend["reject_count"] >= AMEND_REJECT_SURRENDER_N:
                    state.pending_amend = None
                    self._amend_gate_logged.discard(
                        (state.position_id, float(amend["sl"]))
                    )
                    self._persist()
                    logger.critical(
                        "ladder %s: surrendering armed amend after %d "
                        "consecutive broker rejections (sl=%.5f tp=%s) — "
                        "protection remains at the last accepted level "
                        "(refusals never moved it)",
                        state.position_id, amend["reject_count"],
                        float(amend["sl"]), amend.get("tp"),
                    )
                    self._telemetry({
                        "event": "sl_amend_surrendered",
                        "position_id": state.position_id,
                        "sl": amend["sl"], "tp": amend["tp"],
                        "rejects": amend["reject_count"],
                    })
                else:
                    self._log_amend_backoff(state, amend, now)
            return None

        order = evaluate_rung(self.config, state, bid, ask)
        if order is None:
            return None

        # Card ee800b5a: a CANCELLED leg (position recorded closed
        # broker-side externally while the slice was in flight) must never
        # produce a close_position call — not on a re-fire after a
        # stale-clear, not on any later drive of a restored state. Roll the
        # leg back without sending: rung stays unfired for ledger honesty,
        # but the send is hard-blocked (zero close_position IPC).
        if self._slice_leg_cancelled(order.position_id, order.rung_index):
            state.pending_slice = None
            self._persist()
            logger.info(
                "ladder %s: rung %d slice send BLOCKED — leg cancelled "
                "(position recorded closed broker-side; no close_position "
                "issued)",
                state.position_id, order.rung_index + 1,
            )
            self._telemetry({
                "event": "slice_send_blocked_cancelled",
                "position_id": state.position_id,
                "rung": order.rung_index + 1,
                "volume": order.volume,
            })
            return None

        # Card 68254338: persist the pending leg BEFORE sending the close
        # (fix the send→persist window — a crash between send and persist
        # must never lose the in-flight leg and re-fire the rung).
        state.pending_slice = {
            "rung_index": order.rung_index,
            "volume": order.volume,
            "close_reason": order.close_reason,
            "sl_target": order.sl_target,
            "far_tp": order.far_tp,
            "sl_r": self.config.rungs[order.rung_index].sl_r,
            # Wall-clock stamp for the needs_verification age-out.
            "sent_ts": self._time_fn(),
            "r_at_fire": unrealized_r(
                state.entry_price, state.risk_dist, state.side,
                bid if state.side == "long" else ask,
            ),
        }
        # Card 1bd53508 R1(b): honest attribution — a leg re-sent after an
        # age-out-verified clear is tagged so the hard cap (one re-send per
        # leg) can bind on its own age-out.
        if order.rung_index in state.re_send_rungs:
            state.pending_slice["re_send"] = True
            state.pending_slice["source"] = "age_out_verified"
        self._persist()

        sent = False
        if self._slice_closer is not None:
            # d23d3180: carry the registered symbol (may be None on
            # old-schema restores — the executor resolves it fail-closed).
            if self._closer_takes_symbol:
                sent = bool(self._slice_closer(
                    order.position_id, order.volume, state.symbol
                ))
            else:  # legacy 2-arg closer
                sent = bool(self._slice_closer(order.position_id, order.volume))
        # SAFETY (a): send failed / no executor — roll the pending leg back
        # (state returns to pre-send; rung stays unfired, SL untouched; the
        # amend arms only on close CONFIRMATION) and the rung retries on the
        # next tick. The attempted order is still RETURNED as the
        # classification signal (AC observability), but a returned order is
        # NOT a fill — confirmation is exclusively via resolve_close /
        # volume truth. CRITICAL log so ops Eyes see the fail-closed retry.
        if not sent:
            state.pending_slice = None
            self._persist()
            self._log_slice_send_failed(state, order)
            self._telemetry({
                "event": "slice_send_failed", "position_id": state.position_id,
                "rung": order.rung_index + 1, "volume": order.volume,
            })
            return order  # attempted, NOT confirmed — state untouched

        # Rin M2: the in-flight slice was persisted BEFORE the send; the
        # durable pending leg means a crash before the fill event still
        # sees it on restore (no re-fire, no double-close).
        self._telemetry({
            "event": "slice_sent", "position_id": state.position_id,
            "rung": order.rung_index + 1, "volume": order.volume,
            "close_reason": order.close_reason,
            "sl_target": order.sl_target,
        })
        return order

    def _maybe_stale_clear(
        self, state: LadderState, pending: dict, live: float
    ) -> bool:
        """Card 1bd53508 R1(b) age-out-verified stale-leg clearance.

        Precondition (checked by the caller): volume truth is a REAL read
        and UNCHANGED (drop < slice volume). Returns True when the pending
        leg was cleared (rung re-armed, NOT marked fired).

        Two consecutive unchanged-over-age reads must span
        LADDER_PENDING_RESEND_SPAN_S: the first arms
        ``first_unchanged_over_age_ts`` (persisted on the pending leg), the
        second — at least the span later — clears. HARD CAP: a leg tagged
        ``re_send`` (the product of a previous age-out clear) is NEVER
        cleared again — needs_verification + CRITICAL, fail-closed.
        Restarts are idempotent: the tracking ts and the re_send tag both
        ride the persisted pending dict.
        """
        now = self._time_fn()
        sent_ts = float(pending.get("sent_ts") or 0.0)
        if not sent_ts or (now - sent_ts) <= LADDER_PENDING_SLICE_TIMEOUT_S:
            return False  # not aged out — normal needs_verification path
        if pending.get("re_send"):
            # HARD CAP (one re-send per leg): a re-sent leg that aged out
            # again unresolved stays pending forever — the position needs
            # human verification, never an automatic third send.
            key = (state.position_id, pending["rung_index"])
            if key not in self._needs_verification_logged:
                self._needs_verification_logged.add(key)
                logger.critical(
                    "LADDER %s: RE-SENT pending rung %d leg (%.4f, "
                    "source=%s) aged out unresolved AGAIN — HARD CAP "
                    "reached (one re-send per leg); needs_verification, "
                    "fail-closed, NEVER cleared automatically",
                    state.position_id, pending["rung_index"] + 1,
                    pending["volume"], pending.get("source", "age_out_verified"),
                )
                self._telemetry({
                    "event": "pending_slice_re_send_cap",
                    "position_id": state.position_id,
                    "rung": pending["rung_index"] + 1,
                    "volume": pending["volume"],
                    "live_volume": live,
                })
            return False
        first = pending.get("first_unchanged_over_age_ts")
        if first is None:
            # First unchanged-over-age read: arm the span (persisted —
            # idempotent across restarts).
            pending["first_unchanged_over_age_ts"] = now
            self._persist()
            return False
        if (now - float(first)) < LADDER_PENDING_RESEND_SPAN_S:
            return False  # span not yet met — still the first window
        # Two consecutive unchanged-over-age reads spanning the bound:
        # the leg never filled. Clear WITHOUT adding to rungs_fired so the
        # rung machinery may fire fresh; tag the rung so the re-sent leg
        # carries re_send=True / source='age_out_verified' and can never
        # be auto-cleared again.
        state.pending_slice = None
        state.re_send_rungs.add(pending["rung_index"])
        self._persist()
        logger.critical(
            "ladder %s: stale pending leg cleared — volume truth unchanged, "
            "rung re-armed (rung %d, leg %.4f; re-send tagged "
            "age_out_verified, one re-send max)",
            state.position_id, pending["rung_index"] + 1, pending["volume"],
        )
        self._telemetry({
            "event": "pending_slice_stale_cleared",
            "position_id": state.position_id,
            "rung": pending["rung_index"] + 1,
            "volume": pending["volume"],
            "live_volume": live,
            "re_send": True,
            "source": "age_out_verified",
        })
        return True

    # ── close-event resolution (§4.2 seam) ──
    def resolve_close(self, position_id: str, close_volume: float | None) -> dict:
        """Classify a close event for a managed position.

        Returns ``{"kind": CLOSE_PARTIAL|CLOSE_TERMINAL, "slice_volume":…,
        "rung":…}``. A pending slice close wins (the wire may carry no
        volume); otherwise ``classify_close`` decides; TERMINAL drops the
        state (position fully closed — existing close path takes over).
        """
        pid = str(position_id)
        with self._lock:
            state = self._states.get(pid)
            if state is None:
                return {"kind": CLOSE_TERMINAL, "slice_volume": None,
                        "rung": None, "managed": False}

            pending = state.pending_slice
            if pending is not None:
                # Card 5ffe2472 C3 (owner risk ruling): a broker TP/SL that
                # raced the in-flight slice closes the FULL position
                # server-side. Fail-closed: attribute the pending rung,
                # do NOT re-dispatch the slice, do NOT arm the SL amend —
                # the state drops with the position so each volume closes
                # exactly once.
                if (close_volume is not None and close_volume > 0
                        and close_volume >= state.remaining_volume - 1e-9):
                    state.rungs_fired.add(pending["rung_index"])
                    state.rung_actions.append({
                        "rung": pending["rung_index"] + 1,
                        "r_multiple": round(float(pending.get("r_at_fire") or 0.0), 4),
                        "volume_closed": round(float(pending["volume"]), 6),
                        "sl_before_r": state.sl_r,
                        "sl_after_r": state.sl_r,
                        "close_reason": pending["close_reason"],
                    })
                    actions = list(state.rung_actions)
                    self._states.pop(pid, None)
                    self._persist()
                    logger.critical(
                        "LADDER %s: broker full close (%s) raced pending rung %d "
                        "slice (%.4f) — fail-closed terminal, no re-dispatch, "
                        "no amend (each volume closed exactly once)",
                        pid, close_volume, pending["rung_index"] + 1,
                        pending["volume"],
                    )
                    self._telemetry({
                        "event": "raced_full_close_blocked", "position_id": pid,
                        "close_volume": close_volume,
                        "rung": pending["rung_index"] + 1,
                        "pending_slice_volume": pending["volume"],
                    })
                    return {"kind": CLOSE_TERMINAL,
                            "slice_volume": close_volume,
                            "rung": pending["rung_index"], "managed": True,
                            "gate_granted": state.ladder_managed,
                            "rung_actions": actions}
                state.pending_slice = None
                state.rungs_fired.add(pending["rung_index"])
                state.remaining_volume = max(
                    0.0, state.remaining_volume - pending["volume"]
                )
                # SAFETY (a): the rung is now FILLED (close event seen) —
                # only now is the SL amend armed. Before this point a
                # broker rejection leaves the stop untouched.
                state.pending_amend = {
                    "sl": pending["sl_target"],
                    "tp": pending["far_tp"],
                    "sl_r": pending["sl_r"],
                }
                self._persist()  # Rin M2: armed amend is durable
                # Rung attribution row (AC3): rides on the terminal ledger
                # row via rung_actions.
                state.rung_actions.append({
                    "rung": pending["rung_index"] + 1,
                    "r_multiple": round(float(pending.get("r_at_fire") or 0.0), 4),
                    "volume_closed": round(float(pending["volume"]), 6),
                    "sl_before_r": state.sl_r,
                    "sl_after_r": pending["sl_r"],
                    "close_reason": pending["close_reason"],
                })
                self._persist()
                self._telemetry({
                    "event": "slice_confirmed", "position_id": pid,
                    "rung": pending["rung_index"] + 1,
                    "slice_volume": pending["volume"],
                    "remaining_volume": state.remaining_volume,
                })
                if state.remaining_volume <= 0:
                    actions = list(state.rung_actions)
                    self._states.pop(pid, None)
                    self._persist()
                    return {"kind": CLOSE_TERMINAL,
                            "slice_volume": pending["volume"],
                            "rung": pending["rung_index"], "managed": True,
                            "gate_granted": True,
                            "rung_actions": actions}
                return {"kind": CLOSE_PARTIAL,
                        "slice_volume": pending["volume"],
                        "rung": pending["rung_index"], "managed": True,
                        "gate_granted": True,
                        "rung_actions": list(state.rung_actions)}

            kind = classify_close(close_volume, state.remaining_volume)
            if kind in (CLOSE_TERMINAL, CLOSE_UNKNOWN_VOLUME):
                # No pending slice: an SL/far-TP/manual full close of the
                # remainder — terminal, drop state (existing path runs).
                actions = list(state.rung_actions)
                self._states.pop(pid, None)
                self._persist()
                self._telemetry({
                    "event": "terminal_close", "position_id": pid,
                    "close_volume": close_volume,
                    "gate_granted": state.ladder_managed,
                    "rungs_fired": sorted(state.rungs_fired),
                })
                return {"kind": CLOSE_TERMINAL, "slice_volume": close_volume,
                        "rung": None, "managed": True,
                        "gate_granted": state.ladder_managed,
                        "rung_actions": actions}
            # Unsolicited partial close (manual slice outside the ladder):
            # track the volume but do NOT release the slot mid-trade.
            state.remaining_volume -= close_volume
            self._persist()
            self._telemetry({
                "event": "external_partial", "position_id": pid,
                "slice_volume": close_volume,
                "remaining_volume": state.remaining_volume,
            })
            return {"kind": CLOSE_PARTIAL, "slice_volume": close_volume,
                    "rung": None, "managed": True}
