"""evidence.py — GATE-1 evidence compiler (dry-run, read-only).

The compiler turns an in-memory projection of the paper ledger/stats into an
:class:`~cabal_gate.types.EvidenceSet`. It is **pure**: it reads the values it
is handed and writes nothing, anywhere. The path-allowlist assertion of NFR-2
builds on this — the only I/O surface in the whole gate is the audit record and
the outbox (GATE-7), neither of which lives here.

Three rules from the spec are enforced structurally:

* **Fail-closed metrics (§3 GATE-1, §8).** An absent, uncomputable, or
  empty-window metric yields a non-OK :class:`Metric` and therefore
  ``evidence-incomplete`` — never a fabricated number, and never a silent 0.0
  standing in for "we could not measure this".
* **Holdout (§3 GATE-1).** The evaluation window must be disjoint from the
  bar's derivation window; :func:`assert_holdout_disjoint` refuses overlaps.
* **Multiplicity (§3 GATE-1).** ``candidates_considered`` (best-of-N) travels
  with the evidence so the bar evaluator can apply the stricter bar and the case
  can record N.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

from .types import (
    DrawdownUnit,
    EvidenceSet,
    EvidenceWindow,
    Metric,
    SignalRef,
    SignalStats,
    Trade,
)


class HoldoutViolation(ValueError):
    """The evaluation window overlaps the bar-derivation window (GATE-1)."""


# ---------------------------------------------------------------------------
# Window selection
# ---------------------------------------------------------------------------


def trades_in_window(trades: Iterable[Trade], window: EvidenceWindow) -> list[Trade]:
    """Return the trades closed inside ``window`` — the read-only projection."""
    return [t for t in trades if window.contains(t.closed_at)]


def assert_holdout_disjoint(
    evaluation_window: EvidenceWindow,
    derived_window: EvidenceWindow,
) -> None:
    """Raise :class:`HoldoutViolation` unless the two windows are disjoint.

    GATE-1: "the evaluation window MUST be disjoint from the bar-derivation
    window; a bar derived on window W is evaluated on W+1 onward." Evaluating a
    bar on the data it was derived from is in-sample evaluation, which is the
    exact defect the holdout rule exists to prevent.
    """
    if evaluation_window.overlaps(derived_window):
        raise HoldoutViolation(
            f"holdout violation: evaluation window {evaluation_window.label} "
            f"[{evaluation_window.start.isoformat()}, {evaluation_window.end.isoformat()}) "
            f"overlaps derivation window {derived_window.label} "
            f"[{derived_window.start.isoformat()}, {derived_window.end.isoformat()})"
        )


# ---------------------------------------------------------------------------
# Metric derivation
# ---------------------------------------------------------------------------


def compute_trade_count(trades: Sequence[Trade]) -> Metric:
    """Trade count over the window. Zero trades is a genuine zero *only* when
    the window itself was well-formed; an empty window is its own state.

    The caller is responsible for distinguishing the two: this function reports
    a genuine count for whatever it is given, and
    :func:`compile_evidence` overrides it to ``EMPTY_WINDOW`` when the window
    carries no observations at all.
    """
    return Metric.ok("trade_count", float(len(trades)))


def compute_max_drawdown(
    trades: Sequence[Trade],
    unit: DrawdownUnit = DrawdownUnit.FRACTION_OF_PEAK,
) -> Metric:
    """Max peak-to-trough drawdown of the cumulative net PnL series.

    **One unit semantic, named by the caller (M1).** Slice S1 computed a
    fraction when the equity peak went above zero and absolute currency when it
    never did, then compared both against the *same* ``bar.max_drawdown`` —
    0.0377 and 30.0 are not commensurable numbers, and which one you got
    depended on the sign of the ledger rather than on any ratified decision.
    The unit is now an explicit parameter carrying the bar's semantics, and the
    evidence records which unit it actually used so the evaluator can refuse a
    mismatch instead of assuming one.

    Under :attr:`DrawdownUnit.FRACTION_OF_PEAK` a peak that never went positive
    yields ``UNCOMPUTABLE`` — a fraction of a non-positive peak is undefined,
    and the absolute-currency number is precisely the silent fallback this
    replaces. That is a fail-closed result, not a defect: such a bar should be
    ratified in ``ABSOLUTE_CURRENCY`` (a Owner item) or not at all.

    A flat or winning series is a genuine ``0.0``; a ``None``/NaN input yields
    ``UNCOMPUTABLE`` rather than 0.0, the hostile-fixture distinction §8 calls
    for.
    """
    if not trades:
        return Metric.empty_window("max_drawdown")

    pnl: list[float] = []
    for trade in trades:
        if trade.net_pnl is None or not math.isfinite(trade.net_pnl):
            return Metric.uncomputable("max_drawdown")
        pnl.append(float(trade.net_pnl))

    equity = 0.0
    peak = 0.0
    worst = 0.0
    for step in pnl:
        equity += step
        peak = max(peak, equity)
        drawdown = peak - equity
        if drawdown > worst:
            worst = drawdown

    if unit is DrawdownUnit.ABSOLUTE_CURRENCY:
        return Metric.ok("max_drawdown", worst)
    if peak > 0:
        return Metric.ok("max_drawdown", worst / peak)
    return Metric.uncomputable("max_drawdown")


def compute_fp_adjusted_win_rate(
    trades: Sequence[Trade],
    stats: SignalStats,
) -> Metric:
    """False-positive-adjusted win rate at the active confidence threshold.

    The adjustment subtracts the calibrated false-positive baseline: a raw win
    rate overstates skill when the strategy fires on noise. The rate is computed
    over trades that met the *active confidence threshold* carried by the bar's
    stats block.
    """
    threshold = stats.confidence_threshold
    if threshold is None:
        return Metric.uncomputable("win_rate")
    baseline = stats.fp_baseline
    if baseline is None:
        return Metric.uncomputable("win_rate")

    qualified = [t for t in trades if t.confidence >= threshold]
    if not qualified:
        return Metric.empty_window("win_rate")

    raw_wins = sum(1 for t in qualified if t.is_win)
    raw_rate = raw_wins / len(qualified)
    adjusted = raw_rate - baseline
    # A negative adjusted rate is a real measurement, not an error: keep it.
    return Metric.ok("win_rate", adjusted)


def compile_evidence(
    signal: SignalRef,
    trades: Iterable[Trade],
    stats: SignalStats | None,
    window: EvidenceWindow,
    candidates_considered: int = 1,
    drawdown_unit: DrawdownUnit = DrawdownUnit.FRACTION_OF_PEAK,
) -> EvidenceSet:
    """Compile the full evidence set for one signal over one window.

    Fail-closed ordering matters: window emptiness is decided before any metric
    is computed, so a dead pipeline can never be mistaken for a strategy with no
    losses.

    ``drawdown_unit`` is the unit the *bar* names. It is threaded through and
    recorded on the returned :class:`EvidenceSet` so the evaluator can block a
    unit mismatch rather than compare incommensurable numbers (M1).
    """
    unit = drawdown_unit
    in_window = trades_in_window(trades, window)

    if window.is_empty or not in_window:
        # Empty window: nothing was observed, so nothing may be reported as a
        # measurement. All three metrics are EMPTY_WINDOW -> evidence-incomplete.
        empty = EvidenceSet(
            signal=signal,
            window=window,
            trade_count=Metric.empty_window("trade_count"),
            win_rate=Metric.empty_window("win_rate"),
            max_drawdown=Metric.empty_window("max_drawdown"),
            candidates_considered=max(1, int(candidates_considered)),
            drawdown_unit=unit,
        )
        return empty

    trade_count = compute_trade_count(in_window)

    if stats is None or not stats.heartbeat_source_present:
        # Evidence pipeline is silent: its published numbers cannot be trusted
        # and must not be substituted by locally recomputed ones either.
        return EvidenceSet(
            signal=signal,
            window=window,
            trade_count=trade_count,
            win_rate=Metric.absent("win_rate"),
            max_drawdown=Metric.absent("max_drawdown"),
            candidates_considered=max(1, int(candidates_considered)),
            drawdown_unit=unit,
        )

    win_rate = compute_fp_adjusted_win_rate(in_window, stats)
    max_drawdown = compute_max_drawdown(in_window, unit)

    # A stats block that is alive but carries no usable number at all (nulls
    # across the board) is the "alive-but-useless" fixture from §8. The
    # per-metric statuses above already encode that; nothing is filled in here.
    return EvidenceSet(
        signal=signal,
        window=window,
        trade_count=trade_count,
        win_rate=win_rate,
        max_drawdown=max_drawdown,
        candidates_considered=max(1, int(candidates_considered)),
        drawdown_unit=unit,
    )
