"""Structural placement levels, built from completed bars only.

Every bar-reading function has the shape ``name(bars, t, lookback=5)`` where
``t`` is the integer position of the entry bar. Rows at position ``t`` and
later are never read: all row selection goes through :func:`_completed`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import pandas as pd

from signal_engine.data_types import Swing, SwingType
from signal_engine.swing_detector import SwingDetector

ZONE_TOLERANCE = 0.0025
FIB_RETRACEMENT = 0.618
FIB_EXTENSION = 0.272


@dataclass(frozen=True)
class PlacementLevel:
    """A named structural level and the bar time it became known."""

    kind: str
    price: float
    known_at: Any  # index label of the completed bar that made it known


def _completed(bars: pd.DataFrame, t: int) -> pd.DataFrame:
    """The completed slice: rows strictly below position ``t``.

    The only place rows are selected in this module.
    """
    if t < 1 or t > len(bars):
        raise ValueError(f"t must be in [1, len(bars)] (={len(bars)}), got {t}")
    return bars.iloc[:t]


def _confirmed(
    completed: pd.DataFrame, swings: list[Swing], lookback: int, t: int
) -> list[tuple[Swing, Any]]:
    """Swings confirmed by a completed bar, with their known_at labels.

    A swing at position ``i`` is confirmed only once bar ``i + lookback`` has
    completed: ``i + lookback <= t - 1``. Its known_at is the label at
    position ``i + lookback``.
    """
    out: list[tuple[Swing, Any]] = []
    for s in swings:
        if s.bar_index + lookback <= t - 1:
            out.append((s, completed.index[s.bar_index + lookback]))
    return out


def _detect(completed: pd.DataFrame, lookback: int) -> tuple[list[Swing], list[Swing]]:
    detector = SwingDetector(lookback=lookback)
    return detector.detect_swings(completed["high"], completed["low"])


def swing_zones(bars: pd.DataFrame, t: int, lookback: int = 5) -> list[PlacementLevel]:
    """Support/resistance zones: groups of at least two same-type swings."""
    completed = _completed(bars, t)
    high_swings, low_swings = _detect(completed, lookback)

    def zones(swings: list[Swing], top_kind: str, bottom_kind: str):
        confirmed = _confirmed(completed, swings, lookback, t)
        groups: list[list[tuple[Swing, Any]]] = []
        for s, known_at in confirmed:  # time order (detector output is sorted)
            if groups:
                first_price = groups[-1][0][0].price
                if abs(s.price - first_price) <= ZONE_TOLERANCE * abs(first_price):
                    groups[-1].append((s, known_at))
                    continue
            groups.append([(s, known_at)])
        # (earliest member position, top, bottom) for global output ordering.
        return [
            (
                group[0][0].bar_index,
                PlacementLevel(top_kind, max(s.price for s, _ in group), max(k for _, k in group)),
                PlacementLevel(bottom_kind, min(s.price for s, _ in group), max(k for _, k in group)),
            )
            for group in groups
            if len(group) >= 2  # a lone swing is not a zone
        ]

    all_zones = zones(low_swings, "support_zone_top", "support_zone_bottom") + zones(
        high_swings, "resistance_zone_top", "resistance_zone_bottom"
    )
    all_zones.sort(key=lambda item: item[0])  # zones by their earliest member
    return [level for _, top, bottom in all_zones for level in (top, bottom)]


def prior_day_levels(bars: pd.DataFrame, t: int) -> list[PlacementLevel]:
    """Prior calendar day's high and low."""
    completed = _completed(bars, t)
    dates = [pd.Timestamp(label).date() for label in completed.index]
    current = dates[-1]
    prior = None
    for d in dates:  # first occurrence order; labels are in time order
        if d < current:
            prior = d  # keep the latest strictly-before date seen
    if prior is None:
        return []
    day_positions = [i for i, d in enumerate(dates) if d == prior]
    highs = completed["high"].iloc[day_positions]
    lows = completed["low"].iloc[day_positions]
    known_at = completed.index[day_positions[-1]]
    return [
        PlacementLevel("prior_day_high", float(highs.max()), known_at),
        PlacementLevel("prior_day_low", float(lows.min()), known_at),
    ]


def fibonacci_levels(
    bars: pd.DataFrame, t: int, lookback: int = 5
) -> list[PlacementLevel]:
    """61.8% retracement and 127.2% extension of the defining confirmed swing."""
    completed = _completed(bars, t)
    high_swings, low_swings = _detect(completed, lookback)
    highs = _confirmed(completed, high_swings, lookback, t)
    lows = _confirmed(completed, low_swings, lookback, t)
    if not highs or not lows:
        return []
    high = max(highs, key=lambda pair: pair[0].bar_index)
    low = max(lows, key=lambda pair: pair[0].bar_index)
    if high[0].bar_index == low[0].bar_index:
        return []
    rng = high[0].price - low[0].price
    known_at = max(high[1], low[1])
    if high[0].bar_index > low[0].bar_index:
        # Up-swing: high later.
        retr = high[0].price - FIB_RETRACEMENT * rng
        ext = high[0].price + FIB_EXTENSION * rng
    else:
        # Down-swing: low later.
        retr = low[0].price + FIB_RETRACEMENT * rng
        ext = low[0].price - FIB_EXTENSION * rng
    return [
        PlacementLevel("fib_retracement_618", retr, known_at),
        PlacementLevel("fib_extension_1272", ext, known_at),
    ]


def round_numbers(entry_price: float, step: float, known_at: Any) -> list[PlacementLevel]:
    """Round numbers one step above and below the entry price."""
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")
    count = math.floor(entry_price / step)
    if step * count == entry_price:
        # On a multiple: the neighbours one step away, not the entry itself.
        return [
            PlacementLevel("round_number_above", step * (count + 1), known_at),
            PlacementLevel("round_number_below", step * (count - 1), known_at),
        ]
    return [
        PlacementLevel("round_number_above", step * (count + 1), known_at),
        PlacementLevel("round_number_below", step * count, known_at),
    ]
