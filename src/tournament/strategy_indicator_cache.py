"""Per-algorithm incremental indicator caches -- F3 (card 1a08aed2).

Root cause (cycle-001-report.md F3 + card RESUMABLE STATE): the tournament
harness re-walks each strategy indicator function over the whole state.bars
window on every bar, so each strategy is O(N) per bar => O(N^2) per cell.
The generic cache in tournament.indicator_cache is deliberately NOT loaded
by the harness (equivalence-drift risk across heterogeneous implementations,
allow-list mismatch), so this module provides ALGORITHM-MATCHED caches for
exactly the four hot functions the F3 investigation identified:

1. strategies.rsi_threshold._rsi_wilder -- Wilder RSI on close deltas.
   The strategy calls it TWICE per evaluate: (closes, period) and
   (closes[:-1], period) (prev-RSI for cross detection).  A TWO-SLOT cache
   (current + previous-bar snapshot) serves both lists in O(1).
2. strategies.dual_tf_squeeze_pro._calculate_adx -- SLIDING-WINDOW
   MEAN-OF-DX algorithm (NOT Wilder ADX): the mean, over every window of
   `period` consecutive TR/+DM/-DM values, of the windowed DX.  Cached with
   frozen-prefix accumulation plus a freshly recomputed tail window, which
   also stays exact when the synthetic-H1 tail bar MUTATES in place between
   calls (hour still in progress).  Last-ULP exact vs the inline re-walk
   (~1e-14 absolute difference; the frozen-prefix sum reassociates the
   arithmetic -- NOT bit-exact).
3. strategies.dual_tf_squeeze_pro._calculate_rsi -- Wilder RSI on deltas
   with a 50.0 pre-warmup value (single slot, harness stream).
4. forex_bot.factory.templates.indicators adx()/rsi() -- incremental
   Wilder ADX (decay running sums + DX seed mean) and Wilder RSI
   (gain-dependent zero-loss rule).  Wired for the wave-5 confluence
   strategies; the indicators module attrs are patched too so
   compute_feature_vector (called per evaluate via _features) hits the
   cache as well.

   TOURNAMENT-HARNESS REACHABILITY GAP: the confluence caches above are NOT
   reachable from the tournament harness.  KillzoneAdxConfluenceStrategy
   ("kz-adx-v5"), DonchianRsiRegimeStrategy ("dc-rsi-v5") and
   SqueezeVolumeConfluenceStrategy ("sq-vol-v5") are absent from the
   17-entry STRATEGY_CLASS_MAP (src/tournament/harness.py:60), so the harness
   can never instantiate them; and the harness's config= construction branch
   would call cls(config=None), so V2StrategyBase._signal would hit
   pip_size(self.config.symbol) on None.  Today the confluence binding is
   exercised only by direct-module callers (the paper engine,
   confluence_grids.py) and by the tests.  Unblocking it needs BOTH a
   V2Config()-aware construction path in the harness AND the two map-count
   test files updated from 17 to 20:
   tests/tournament/test_harness_adapter_resolution.py and
   tests/tournament/test_tournament_root_fix.py.

Equivalence contract: every cached value matches the inline re-walk to within
floating-point reassociation (structural argument in this file; the
dual_tf_squeeze_pro ADX path is LAST-ULP exact, ~1e-14 absolute difference,
because the frozen-prefix sum reassociates the arithmetic -- NOT bit-exact;
pinned bar-by-bar at 1e-9 tolerance plus full-cell signal identity by
tests/tournament/test_f3_indicator_cache.py).  Any call pattern a cache does
not recognise (unexpected list length, foreign stream, non-default period)
falls back to the ORIGINAL function -- the cache can only lose the
optimisation, never correctness.

Constraint (card rule, mirrors b1bb93e8): strategy SOURCE files stay
byte-identical.  This module only swaps module function attributes in
memory and restores them on exit via _CacheRestorer.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field, replace
from typing import Any, Callable

__all__ = [
    "CacheSummary",
    "StrategyIndicatorCache",
    "install_strategy_indicator_cache",
]


# -- Shared bookkeeping ------------------------------------------------------


@dataclass
class CacheSummary:
    """What the install actually patched (workboard proof packet)."""

    strategy_id: str
    module_name: str
    patched: list[tuple[str, str]] = field(default_factory=list)  # (module, attr)
    skipped: list[str] = field(default_factory=list)


class _CacheRestorer:
    """Context manager restoring every swapped module attribute."""

    def __init__(self, restore_map: dict[tuple[str, str], Any]) -> None:
        self._restore_map = restore_map

    def __enter__(self) -> "_CacheRestorer":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        for (module_name, attr_name), orig in self._restore_map.items():
            setattr(importlib.import_module(module_name), attr_name, orig)
        return False


class StrategyIndicatorCache:
    """Advanced once per harness bar; answers patched calls in O(1)/O(period)."""

    def __init__(self) -> None:
        self._advancers: list[Any] = []

    def advance_bar(self, bar: Any) -> None:
        for advancer in self._advancers:
            advancer.advance_bar(bar)


# -- Wilder RSI on close deltas ----------------------------------------------
# Matches strategies.rsi_threshold._rsi_wilder,
# strategies.dual_tf_squeeze_pro._calculate_rsi and
# forex_bot.factory.templates.indicators.rsi -- identical seed (simple mean of
# the first `period` close-to-close deltas) and identical Wilder recursion.
# The only differences are the warm-up and zero-loss terminal rules, both
# parameterised here.


@dataclass
class _WilderRsiCore:
    period: int
    zero_loss_rule: str = "always_100"  # "always_100" | "gain_dependent"
    n_changes: int = 0
    gain_sum: float = 0.0  # seed-phase sums (first `period` deltas)
    loss_sum: float = 0.0
    avg_gain: float = 0.0
    avg_loss: float = 0.0
    smoothed: bool = False
    prev_close: float | None = None

    def advance(self, close: float) -> None:
        if self.prev_close is None:
            self.prev_close = close
            return
        change = close - self.prev_close
        gain = change if change > 0 else 0.0
        loss = -change if change < 0 else 0.0
        if not self.smoothed:
            self.gain_sum += gain
            self.loss_sum += loss
            self.n_changes += 1
            if self.n_changes >= self.period:
                self.avg_gain = self.gain_sum / self.period
                self.avg_loss = self.loss_sum / self.period
                self.smoothed = True
        else:
            p = self.period
            self.avg_gain = (self.avg_gain * (p - 1) + gain) / p
            self.avg_loss = (self.avg_loss * (p - 1) + loss) / p
        self.prev_close = close

    def value(self) -> float | None:
        if not self.smoothed:
            return None
        if self.avg_loss == 0.0:
            if self.zero_loss_rule == "gain_dependent":
                return 100.0 if self.avg_gain > 0.0 else 50.0
            return 100.0
        rs = self.avg_gain / self.avg_loss
        return 100.0 - (100.0 / (1.0 + rs))


class _TwoSlotWilderRsiBinder:
    """rsi_threshold._rsi_wilder: serves (closes) and (closes[:-1]) in O(1).

    Slot semantics (the harness advances exactly one bar per iteration):
      * cur  = Wilder state over the first n_seen closes;
      * prev = snapshot of cur BEFORE the last advance = state over
        n_seen - 1 closes = the closes[:-1] list of this bar.
    """

    self_reconciling = False

    def __init__(self, period: int) -> None:
        self.period = period
        self.cur = _WilderRsiCore(period=period, zero_loss_rule="always_100")
        self.prev = _WilderRsiCore(period=period, zero_loss_rule="always_100")
        self.n_seen = 0
        self.first_close: float | None = None

    def advance_bar(self, bar: Any) -> None:
        self.prev = replace(self.cur)  # snapshot BEFORE advancing
        self.cur.advance(bar.close)
        self.n_seen += 1
        if self.first_close is None:
            self.first_close = bar.close

    def _guard_ok(self, closes: list, n: int) -> bool:
        return n > 0 and (self.first_close is None or closes[0] == self.first_close)

    def make_wrapper(self, orig: Callable) -> Callable:
        period = self.period
        binder = self

        def wrapper(closes, period: int = period):
            if period != binder.period:
                return orig(closes, period)
            n = len(closes)
            if n == binder.n_seen and binder._guard_ok(closes, n):
                return binder.cur.value()  # current slot
            if n == binder.n_seen - 1 and binder._guard_ok(closes, n):
                return binder.prev.value()  # closes[:-1] slot
            return orig(closes, period)  # unknown shape -> original

        wrapper.__name__ = getattr(orig, "__name__", "wrapper")
        wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
        return wrapper


class _BarsWilderRsiBinder:
    """Single-slot Wilder RSI over a bars or closes harness stream.

    bars_input=True reads bar.close off Bar objects (dual_tf
    _calculate_rsi; warm-up value 50.0).  bars_input=False is fed close
    VALUES (factory rsi; warm-up None, gain-dependent zero-loss rule).
    Unknown call shapes fall back to the original function.
    """

    self_reconciling = False

    def __init__(
        self, period: int, *, bars_input: bool, warmup_value: float | None
    ) -> None:
        self.period = period
        self.bars_input = bars_input
        self.warmup_value = warmup_value
        self.core = _WilderRsiCore(
            period=period,
            zero_loss_rule="gain_dependent" if not bars_input else "always_100",
        )
        self.n_seen = 0
        self.first_value: float | None = None

    def advance_bar(self, bar: Any) -> None:
        # Accept both Bar-like objects (harness bars stream) and raw close
        # values (closes stream) — the wrapper only ever sees lists whose
        # elements match whichever stream this binder was built for.
        close = bar.close if hasattr(bar, "close") else float(bar)
        self.core.advance(close)
        self.n_seen += 1
        if self.first_value is None:
            self.first_value = close

    def make_wrapper(self, orig: Callable) -> Callable:
        period = self.period
        binder = self

        def wrapper(bars, period: int = period):
            if period != binder.period:
                return orig(bars, period)
            n = len(bars)
            if binder.n_seen > 0 and n == binder.n_seen:
                head = bars[0].close if binder.bars_input else bars[0]
                if binder.first_value is None or head == binder.first_value:
                    v = binder.core.value()
                    return binder.warmup_value if v is None else v
            return orig(bars, period)

        wrapper.__name__ = getattr(orig, "__name__", "wrapper")
        wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
        return wrapper


# -- Sliding-window mean-of-DX (dual_tf_squeeze_pro._calculate_adx) ----------
# Inline algorithm: for EVERY window of `period` consecutive TR/+DM/-DM
# values, DX_j = 100*|pdi-mdi|/(pdi+mdi) from window sums; result = mean of
# ALL windows.  Windows = len(bars) - period; 0.0 while len(bars) < 2p+1.
#
# Cache: windows that no longer touch the mutable tail bar are FOLDED once
# into s_frozen (left-to-right, same order as the inline sum(dxs)); the tail
# window is recomputed fresh on every call, so in-place mutation of the
# synthetic-H1 tail bar stays exact.  No subtraction of the frozen prefix,
# but the frozen-prefix sum reassociates the arithmetic: LAST-ULP exact
# (~1e-14), not bit-exact.


@dataclass
class _WindowedMeanDxCore:
    period: int
    n_bars: int = 0
    prev_high: float | None = None  # frozen bar n-2
    prev_low: float | None = None
    prev_close: float | None = None
    last_high: float | None = None  # current bar n-1 (mutable tail)
    last_low: float | None = None
    last_close: float | None = None
    tr_ring: list[float] = field(default_factory=list)
    pdm_ring: list[float] = field(default_factory=list)
    mdm_ring: list[float] = field(default_factory=list)
    s_frozen: float = 0.0
    c_frozen: int = 0

    def _deriv(self, hi: float, lo: float) -> tuple[float, float, float]:
        up = hi - self.prev_high
        down = self.prev_low - lo
        tr = max(hi - lo, abs(hi - self.prev_close), abs(lo - self.prev_close))
        pdm = up if up > down and up > 0 else 0.0
        mdm = down if down > up and down > 0 else 0.0
        return tr, pdm, mdm

    def _push(self, tr: float, pdm: float, mdm: float) -> None:
        p = self.period
        if len(self.tr_ring) >= p:
            self.tr_ring.pop(0)
            self.pdm_ring.pop(0)
            self.mdm_ring.pop(0)
        self.tr_ring.append(tr)
        self.pdm_ring.append(pdm)
        self.mdm_ring.append(mdm)

    def _tail_dx(self) -> float:
        p = self.period
        seg_atr = sum(self.tr_ring) / p
        if seg_atr <= 0:
            return 0.0
        seg_pdi = 100.0 * (sum(self.pdm_ring) / p) / seg_atr
        seg_mdi = 100.0 * (sum(self.mdm_ring) / p) / seg_atr
        denom = seg_pdi + seg_mdi
        if denom == 0:
            return 0.0
        return 100.0 * abs(seg_pdi - seg_mdi) / denom

    def _refresh_tail(self, bar: Any) -> None:
        self.last_high = bar.high
        self.last_low = bar.low
        self.last_close = bar.close
        if self.n_bars >= 2 and self.tr_ring:
            tr, pdm, mdm = self._deriv(bar.high, bar.low)
            self.tr_ring[-1] = tr
            self.pdm_ring[-1] = pdm
            self.mdm_ring[-1] = mdm

    def _append(self, bar: Any) -> None:
        if self.n_bars == 0:
            self.last_high = bar.high
            self.last_low = bar.low
            self.last_close = bar.close
            self.n_bars = 1
            return
        # The current tail bar just froze -> its window becomes final; fold it.
        if len(self.tr_ring) >= self.period:
            self.s_frozen += self._tail_dx()
            self.c_frozen += 1
        self.prev_high = self.last_high
        self.prev_low = self.last_low
        self.prev_close = self.last_close
        tr, pdm, mdm = self._deriv(bar.high, bar.low)
        self._push(tr, pdm, mdm)
        self.last_high = bar.high
        self.last_low = bar.low
        self.last_close = bar.close
        self.n_bars += 1

    def reconcile(self, bars: list) -> None:
        n = len(bars)
        if n == 0 or n < self.n_bars:
            return
        # Refresh the mutable tail BEFORE freezing/appending so folds use
        # the bar final (post-mutation) values.
        if self.n_bars > 0:
            tail = bars[self.n_bars - 1]
            if (tail.high, tail.low, tail.close) != (
                self.last_high, self.last_low, self.last_close
            ):
                self._refresh_tail(tail)
        while self.n_bars < n:
            self._append(bars[self.n_bars])

    def value(self) -> float:
        if self.n_bars < 2 * self.period + 1:
            return 0.0
        return (self.s_frozen + self._tail_dx()) / (self.c_frozen + 1)


class _WindowedMeanDxBinder:
    """dual_tf_squeeze_pro._calculate_adx -- self-reconciling (H1 stream)."""

    # NOT advanced by the harness: _h1_bars is an independent synthetic-H1
    # stream that grows ~every 4 M15 bars and mutates in place mid-hour.
    self_reconciling = True

    def __init__(self, period: int) -> None:
        self.period = period
        self.core = _WindowedMeanDxCore(period=period)

    def make_wrapper(self, orig: Callable) -> Callable:
        period = self.period
        binder = self

        def wrapper(bars, period: int = period):
            if period != binder.period:
                return orig(bars, period)
            n = len(bars)
            if n >= binder.core.n_bars and n > 0:
                binder.core.reconcile(bars)
                return binder.core.value()
            return orig(bars, period)

        wrapper.__name__ = getattr(orig, "__name__", "wrapper")
        wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
        return wrapper


# -- Incremental Wilder ADX (factory templates indicators.adx) ---------------
# Inline: seed sums for the first `period` TR/+DM/-DM, then Wilder decay
# s = s - s/p + x per bar; DX per bar; ADX = mean of the first `period` DX
# values, then Wilder-smoothed.  None until 2*period+1 bars (the inline
# guard n < 2*period+1 makes the sub-seed-mean branch unreachable).


@dataclass
class _WilderAdxCore:
    period: int
    n_tr: int = 0
    seed_tr: float = 0.0
    seed_pdm: float = 0.0
    seed_mdm: float = 0.0
    tr_s: float = 0.0
    pdm_s: float = 0.0
    mdm_s: float = 0.0
    seeded: bool = False
    dx_n: int = 0
    dx_seed_sum: float = 0.0
    adx_val: float = 0.0
    adx_ready: bool = False
    prev_high: float | None = None
    prev_low: float | None = None
    prev_close: float | None = None

    def _dx_step(self) -> None:
        p = self.period
        if self.tr_s <= 0:
            dx = 0.0
        else:
            pdi = 100.0 * self.pdm_s / self.tr_s
            mdi = 100.0 * self.mdm_s / self.tr_s
            denom = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0
        self.dx_n += 1
        if not self.adx_ready:
            self.dx_seed_sum += dx
            if self.dx_n >= p:
                self.adx_val = self.dx_seed_sum / p
                self.adx_ready = True
        else:
            self.adx_val = (self.adx_val * (p - 1) + dx) / p

    def advance_bar(self, bar: Any) -> None:
        if self.prev_high is None:
            self.prev_high = bar.high
            self.prev_low = bar.low
            self.prev_close = bar.close
            return
        hi, lo = bar.high, bar.low
        up = hi - self.prev_high
        down = self.prev_low - lo
        tr = max(hi - lo, abs(hi - self.prev_close), abs(lo - self.prev_close))
        pdm = up if up > down and up > 0 else 0.0
        mdm = down if down > up and down > 0 else 0.0
        p = self.period
        if not self.seeded:
            self.seed_tr += tr
            self.seed_pdm += pdm
            self.seed_mdm += mdm
            self.n_tr += 1
            if self.n_tr >= p:
                self.tr_s = self.seed_tr
                self.pdm_s = self.seed_pdm
                self.mdm_s = self.seed_mdm
                self.seeded = True
                # NOTE: no DX here — the inline algorithm's first DX comes
                # only AFTER the first decay update (i = period), never from
                # the bare seed sums.
        else:
            self.tr_s = self.tr_s - self.tr_s / p + tr
            self.pdm_s = self.pdm_s - self.pdm_s / p + pdm
            self.mdm_s = self.mdm_s - self.mdm_s / p + mdm
            self._dx_step()
        self.prev_high = hi
        self.prev_low = lo
        self.prev_close = bar.close

    def value(self) -> float | None:
        return self.adx_val if self.adx_ready else None


class _BarsWilderAdxBinder:
    """factory templates indicators.adx -- harness bars stream."""

    self_reconciling = False

    def __init__(self, period: int) -> None:
        self.period = period
        self.core = _WilderAdxCore(period=period)
        self.n_seen = 0

    def advance_bar(self, bar: Any) -> None:
        self.core.advance_bar(bar)
        self.n_seen += 1

    def make_wrapper(self, orig: Callable) -> Callable:
        period = self.period
        binder = self

        def wrapper(bars, period: int = period):
            if period != binder.period:
                return orig(bars, period)
            if binder.n_seen > 0 and len(bars) == binder.n_seen:
                return binder.core.value()
            return orig(bars, period)

        wrapper.__name__ = getattr(orig, "__name__", "wrapper")
        wrapper.__wrapped__ = orig  # type: ignore[attr-defined]
        return wrapper


# -- Binding table (curated allow-list; reviewed path for new entries) -------


def _two_slot_rsi(period: int = 14) -> _TwoSlotWilderRsiBinder:
    return _TwoSlotWilderRsiBinder(period=period)


def _dual_tf_rsi(period: int = 14) -> _BarsWilderRsiBinder:
    return _BarsWilderRsiBinder(period=period, bars_input=True, warmup_value=50.0)


def _factory_rsi(period: int = 14) -> _BarsWilderRsiBinder:
    return _BarsWilderRsiBinder(period=period, bars_input=False, warmup_value=None)


def _windowed_adx(period: int = 14) -> _WindowedMeanDxBinder:
    return _WindowedMeanDxBinder(period=period)


def _wilder_adx(period: int = 14) -> _BarsWilderAdxBinder:
    return _BarsWilderAdxBinder(period=period)


# strategy module -> {attr: binder factory}
_BINDINGS: dict[str, dict[str, Callable[[], Any]]] = {
    "strategies.rsi_threshold": {
        "_rsi_wilder": _two_slot_rsi,
    },
    "strategies.dual_tf_squeeze_pro": {
        "_calculate_adx": _windowed_adx,
        "_calculate_rsi": _dual_tf_rsi,
    },
    "forex_bot.factory.templates.strategies_confluence": {
        "adx": _wilder_adx,
        "rsi": _factory_rsi,
    },
}

# The confluence strategies import adx/rsi BY VALUE from the indicators
# module, AND indicators.compute_feature_vector resolves rsi/adx through the
# indicators module globals -- patch BOTH so every per-evaluate call is cached.
_EXTRA_PATCH_MODULES: dict[str, tuple[str, dict[str, Callable[[], Any]]]] = {
    "forex_bot.factory.templates.strategies_confluence": (
        "forex_bot.factory.templates.indicators",
        {"adx": _wilder_adx, "rsi": _factory_rsi},
    ),
}


def install_strategy_indicator_cache(
    strategy: Any,
    strategy_id: str,
) -> tuple[StrategyIndicatorCache, _CacheRestorer, CacheSummary]:
    """Monkey-patch the algorithm-matched indicator caches for one run.

    Returns (cache, restorer, summary).  The harness must call
    cache.advance_bar(bar) once per bar (before evaluate) and exit the
    restorer when the bar loop ends.  Unknown strategy modules get a no-op
    cache (zero behaviour change).  Every unrecognised call shape inside a
    patched function falls back to the ORIGINAL implementation.
    """
    module_name = type(strategy).__module__
    cache = StrategyIndicatorCache()
    summary = CacheSummary(strategy_id=strategy_id, module_name=module_name)

    spec = _BINDINGS.get(module_name)
    if not spec:
        summary.skipped.append(module_name + ":not-in-f3-allow-list")
        return cache, _CacheRestorer({}), summary

    targets: list[tuple[str, dict[str, Callable[[], Any]]]] = [(module_name, spec)]
    extra = _EXTRA_PATCH_MODULES.get(module_name)
    if extra is not None:
        targets.append(extra)

    restore_map: dict[tuple[str, str], Any] = {}
    try:
        for target_module, attr_binders in targets:
            module = importlib.import_module(target_module)
            for attr_name, binder_factory in attr_binders.items():
                key = (target_module, attr_name)
                if key in restore_map:
                    continue
                if not hasattr(module, attr_name):
                    summary.skipped.append(target_module + "." + attr_name + ":missing")
                    continue
                orig = getattr(module, attr_name)
                if not callable(orig):
                    summary.skipped.append(target_module + "." + attr_name + ":not-callable")
                    continue
                binder = binder_factory()
                setattr(module, attr_name, binder.make_wrapper(orig))
                restore_map[key] = orig
                summary.patched.append(key)
                if not binder.self_reconciling:
                    cache._advancers.append(binder)
    except BaseException:
        # Safe restorer: undo every patch already applied before re-raising,
        # so a failed install never leaves monkey-patched module attrs behind.
        for (module_name, attr_name), orig in restore_map.items():
            setattr(importlib.import_module(module_name), attr_name, orig)
        raise

    return cache, _CacheRestorer(restore_map), summary