"""F3 indicator-cache equivalence + complexity tests (card 1a08aed2).

Covers the four algorithm-matched caches in
tournament.strategy_indicator_cache:

* rsi_threshold._rsi_wilder -- two-slot Wilder RSI (current + prev)
* dual_tf_squeeze_pro._calculate_adx -- sliding-window MEAN-OF-DX
  (NOT Wilder ADX), including the synthetic-H1 tail-bar mutation case
* dual_tf_squeeze_pro._calculate_rsi -- Wilder-on-deltas (warm-up 50.0)
* forex_bot.factory.templates.indicators adx()/rsi() -- incremental Wilder

Gates:
  1. bar-by-bar equivalence vs the inline re-walk implementations at
     1e-9 tolerance;
  2. full-cell signal identity across the wave-5 confluence strategies
     (cache installed vs cache absent);
  3. complexity: work scales O(N) -- zero fallbacks to the O(N) original
     plus a wall-clock scaling bound.

Strategy source files are NEVER modified: patches are in-memory module
attribute swaps restored on exit (asserted here).
"""

from __future__ import annotations

import math
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
for _p in (str(_REPO / "src"), str(_REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import strategies.rsi_threshold as rsi_threshold_mod  # noqa: E402
import strategies.dual_tf_squeeze_pro as dual_tf_mod  # noqa: E402
import forex_bot.factory.templates.indicators as indicators_mod  # noqa: E402
from forex_bot.core.types import (  # noqa: E402
    Bar,
    MarketState,
    SessionType,
    TradeDirection,
)
from strategies.rsi_threshold import SimpleRSIThresholdStrategy  # noqa: E402
from strategies.dual_tf_squeeze_pro import DualTFSqueezeProStrategy  # noqa: E402
from forex_bot.factory.templates.strategies_confluence import (  # noqa: E402
    DonchianRsiRegimeStrategy,
    KillzoneAdxConfluenceStrategy,
    SqueezeVolumeConfluenceStrategy,
)
from forex_bot.factory.templates.strategies_v2 import V2Config  # noqa: E402
from tournament.strategy_indicator_cache import (  # noqa: E402
    _windowed_adx,
    install_strategy_indicator_cache,
)


# -- deterministic synthetic bars (never random per run) ---------------------

def _bars(seed: int, count: int, px: float = 2400.0) -> list:
    rng = random.Random(seed)
    t0 = datetime(2024, 3, 4, 0, 0, tzinfo=timezone.utc)
    out = []
    for i in range(count):
        px += rng.uniform(-3.0, 3.2)
        high = px + rng.uniform(0.5, 2.5)
        low = px - rng.uniform(0.5, 2.5)
        out.append(
            Bar(
                time=t0 + timedelta(minutes=15 * i),
                open=px - 0.5,
                high=high,
                low=low,
                close=px,
            )
        )
    return out


def _close(actual, expected, atol: float = 1e-9, tag: str = "") -> None:
    if actual is None or expected is None:
        assert actual is None and expected is None, tag
        return
    assert math.isclose(actual, expected, abs_tol=atol, rel_tol=1e-9), (
        tag + ": cached=" + repr(actual) + " inline=" + repr(expected)
    )


# -- 1. rsi_threshold._rsi_wilder two-slot -----------------------------------

def test_rsi_threshold_two_slot_equivalence_bar_by_bar():
    period = 14
    bars = _bars(11, 120)
    closes_all = [b.close for b in bars]
    orig = rsi_threshold_mod._rsi_wilder
    strategy = SimpleRSIThresholdStrategy()
    cache, restorer, summary = install_strategy_indicator_cache(
        strategy, "rsi_threshold"
    )
    assert ("strategies.rsi_threshold", "_rsi_wilder") in summary.patched
    try:
        assert rsi_threshold_mod._rsi_wilder is not orig
        for n in range(1, len(bars) + 1):
            cache.advance_bar(bars[n - 1])
            closes = closes_all[:n]
            _close(
                rsi_threshold_mod._rsi_wilder(closes, period),
                orig(closes, period),
                tag="cur n=" + str(n),
            )
            _close(
                rsi_threshold_mod._rsi_wilder(closes[:-1], period),
                orig(closes[:-1], period),
                tag="prev n=" + str(n),
            )
    finally:
        restorer.__exit__(None, None, None)
    assert rsi_threshold_mod._rsi_wilder is orig


# -- 2. dual_tf sliding-window mean-of-DX (with tail mutation) ---------------

def test_dual_tf_windowed_adx_equivalence_with_tail_mutation():
    period = 14
    orig = dual_tf_mod._calculate_adx
    strategy = DualTFSqueezeProStrategy()
    cache, restorer, summary = install_strategy_indicator_cache(
        strategy, "dual_tf_squeeze_pro"
    )
    assert ("strategies.dual_tf_squeeze_pro", "_calculate_adx") in summary.patched
    h1 = []
    rng = random.Random(7)
    px = 2400.0
    t0 = datetime(2024, 3, 4, tzinfo=timezone.utc)
    try:
        for step in range(160):
            if step % 5 == 4 and h1:
                # synthetic-H1 tail bar MUTATES in place (hour in progress)
                tail = h1[-1]
                tail.high += rng.uniform(0.0, 1.5)
                tail.low -= rng.uniform(0.0, 1.5)
                tail.close = px
            elif step % 5 == 0 or not h1:
                px += rng.uniform(-3.0, 3.0)
                h1.append(Bar(
                    time=t0 + timedelta(hours=len(h1)),
                    open=px - 0.5, high=px + 2.0, low=px - 2.0, close=px,
                ))
            else:
                tail = h1[-1]
                px += rng.uniform(-3.0, 3.0)
                tail.high = max(tail.high, px + 1.0)
                tail.low = min(tail.low, px - 1.0)
                tail.close = px
            _close(
                dual_tf_mod._calculate_adx(h1, period=period),
                orig(list(h1), period=period),
                tag="wtadx step=" + str(step),
            )
    finally:
        restorer.__exit__(None, None, None)
    assert dual_tf_mod._calculate_adx is orig


# -- 3. dual_tf._calculate_rsi Wilder-on-deltas ------------------------------

def test_dual_tf_rsi_equivalence_bar_by_bar():
    period = 14
    orig = dual_tf_mod._calculate_rsi
    strategy = DualTFSqueezeProStrategy()
    cache, restorer, _summary = install_strategy_indicator_cache(
        strategy, "dual_tf_squeeze_pro"
    )
    m15 = _bars(21, 120)
    try:
        for n in range(1, len(m15) + 1):
            cache.advance_bar(m15[n - 1])
            window = m15[:n]
            _close(
                dual_tf_mod._calculate_rsi(window, period=period),
                orig(list(window), period=period),
                tag="dtsi n=" + str(n),
            )
    finally:
        restorer.__exit__(None, None, None)
    assert dual_tf_mod._calculate_rsi is orig


# -- 4. factory-template Wilder adx()/rsi() ----------------------------------

def test_factory_wilder_adx_and_rsi_equivalence_bar_by_bar():
    period = 14
    orig_adx = indicators_mod.adx
    orig_rsi = indicators_mod.rsi
    strategy = KillzoneAdxConfluenceStrategy(config=V2Config())
    cache, restorer, summary = install_strategy_indicator_cache(
        strategy, "kz-adx-v5"
    )
    assert ("forex_bot.factory.templates.indicators", "adx") in summary.patched
    assert ("forex_bot.factory.templates.indicators", "rsi") in summary.patched
    assert (
        ("forex_bot.factory.templates.strategies_confluence", "adx")
        in summary.patched
    )
    fbars = _bars(31, 200)
    fcloses = [b.close for b in _bars(41, 120)]
    try:
        for n in range(1, len(fbars) + 1):
            cache.advance_bar(fbars[n - 1])
            window = fbars[:n]
            _close(
                indicators_mod.adx(window, period=period),
                orig_adx(list(window), period=period),
                tag="fadx n=" + str(n),
            )
            if n <= len(fcloses):
                closes = fcloses[:n]
                _close(
                    indicators_mod.rsi(closes, period=period),
                    orig_rsi(list(closes), period=period),
                    tag="frsi n=" + str(n),
                )
    finally:
        restorer.__exit__(None, None, None)
    assert indicators_mod.adx is orig_adx
    assert indicators_mod.rsi is orig_rsi


# -- 5. unknown module -> no-op, sources untouched ---------------------------

def test_unknown_module_is_noop():
    from strategies.srmr_plus import SRMRPlusStrategy

    orig = dual_tf_mod._calculate_adx
    strategy = SRMRPlusStrategy()
    cache, restorer, summary = install_strategy_indicator_cache(
        strategy, "srmr_plus"
    )
    try:
        assert summary.patched == []
        assert dual_tf_mod._calculate_adx is orig  # untouched
        cache.advance_bar(_bars(1, 1)[0])  # no-op safe
    finally:
        restorer.__exit__(None, None, None)
    assert dual_tf_mod._calculate_adx is orig


# -- 6. full-cell signal identity across confluence strategies ---------------

_CONFLUENCE = [
    ("kz-adx-v5", KillzoneAdxConfluenceStrategy, {"adx_threshold": 20.0}),
    ("dc-rsi-v5", DonchianRsiRegimeStrategy, {"rsi_regime_floor": 50.0}),
    ("sq-vol-v5", SqueezeVolumeConfluenceStrategy, {"bw_percentile": 25.0}),
]


def _walk_signals(strategy, bars, cached: bool):
    # Mimic the harness bar loop: append -> advance -> evaluate.
    cache = restorer = None
    if cached:
        cache, restorer, _s = install_strategy_indicator_cache(
            strategy, "confluence-identity"
        )
    window = []
    signals = []
    try:
        for i, bar in enumerate(bars):
            window.append(bar)
            if cache is not None:
                cache.advance_bar(bar)
            state = MarketState(bars=window, current_session=SessionType.LONDON)
            sig = strategy.evaluate(state)
            if sig is not None:
                direction = (
                    1 if sig.direction == TradeDirection.LONG else -1
                )
                signals.append((i, direction, sig.stop_loss, sig.take_profit_1))
    finally:
        if restorer is not None:
            restorer.__exit__(None, None, None)
    return signals


@pytest.mark.parametrize("label,cls,kw", _CONFLUENCE)
def test_full_cell_signal_identity_confluence(label, cls, kw):
    bars = _bars(97, 320)
    baseline = _walk_signals(cls(config=V2Config(), **kw), list(bars), cached=False)
    with_cache = _walk_signals(cls(config=V2Config(), **kw), list(bars), cached=True)
    assert len(baseline) == len(with_cache), (
        label + ": signal count diverged baseline=" + str(len(baseline))
        + " cached=" + str(len(with_cache))
    )
    for j, (b, c) in enumerate(zip(baseline, with_cache)):
        assert b[0] == c[0], label + " signal bar index mismatch"
        assert b[1] == c[1], label + " signal direction mismatch"
        _close(c[2], b[2], tag=label + " stop_loss")
        _close(c[3], b[3], tag=label + " tp1")


# -- 7. complexity: O(N) work (zero fallbacks + scaling bound) ---------------

def test_complexity_windowed_adx_scales_linear():
    # Cache path must be O(period) per bar: no fallback to the O(N) original
    # (each fallback re-walks the whole list) and flat per-block wall clock.
    period = 14
    real_orig = dual_tf_mod._calculate_adx
    fallbacks = [0]

    def counting_orig(bars, period=period):
        fallbacks[0] += 1
        return real_orig(bars, period)

    dual_tf_mod._calculate_adx = counting_orig
    binder = _windowed_adx()
    wrapped = binder.make_wrapper(counting_orig)
    try:
        h1 = []
        t0 = datetime(2024, 3, 4, tzinfo=timezone.utc)
        px = 2400.0
        rng = random.Random(51)
        marks = {999: None, 1999: None, 3999: None}
        t_start = time.perf_counter()
        for step in range(4000):
            if step % 4 == 0:
                px += rng.uniform(-3.0, 3.0)
                h1.append(Bar(
                    time=t0 + timedelta(hours=len(h1)),
                    open=px, high=px + 2, low=px - 2, close=px,
                ))
            else:
                tail = h1[-1]
                px += rng.uniform(-3.0, 3.0)
                tail.high = max(tail.high, px + 1)
                tail.low = min(tail.low, px - 1)
                tail.close = px
            wrapped(h1)
            if step in marks:
                marks[step] = time.perf_counter() - t_start
        assert fallbacks[0] == 0, (
            "cache fell back to the O(N) original " + str(fallbacks[0]) + " times"
        )
        # O(N) total => per-1000-bar block cost stays flat; O(N^2) would
        # roughly double block over block.  Bound is generous for CI jitter.
        b1 = marks[999] / 1000.0
        b2 = (marks[1999] - marks[999]) / 1000.0
        b3 = (marks[3999] - marks[1999]) / 2000.0
        per_block = [b1, b2, b3]
        assert max(per_block) < min(per_block) * 8 + 1e-6, (
            "non-linear scaling suspected: " + repr(per_block)
        )
    finally:
        dual_tf_mod._calculate_adx = real_orig
    assert dual_tf_mod._calculate_adx is real_orig


# -- 8. safe restorer: a failed install must restore patched attrs ----------

def test_install_failure_restores_already_patched_attrs(monkeypatch):
    """A failed install must not leak monkey-patched module attributes.

    The install is forced to fail on the SECOND patch target (the factory
    indicators module), so the FIRST target (strategies_confluence) is
    already patched when the exception hits.  Every attribute patched
    before the failure must be back to its ORIGINAL value afterwards, and
    the original exception must propagate to the caller.
    """
    import importlib as _importlib

    import forex_bot.factory.templates.strategies_confluence as confluence_mod

    orig_conf_adx = confluence_mod.adx
    orig_conf_rsi = confluence_mod.rsi
    orig_ind_adx = indicators_mod.adx
    orig_ind_rsi = indicators_mod.rsi
    real_import_module = _importlib.import_module
    seen = {"patched_before_failure": False}

    def failing_import(name, *args, **kwargs):
        if name == "forex_bot.factory.templates.indicators":
            seen["patched_before_failure"] = (
                confluence_mod.adx is not orig_conf_adx
            )
            raise RuntimeError("boom: simulated import failure")
        return real_import_module(name, *args, **kwargs)

    strategy = KillzoneAdxConfluenceStrategy(config=V2Config())
    monkeypatch.setattr(_importlib, "import_module", failing_import)

    with pytest.raises(RuntimeError, match="simulated import failure"):
        install_strategy_indicator_cache(strategy, "kz-adx-v5")

    assert seen["patched_before_failure"], (
        "restore path not exercised: nothing was patched before the failure"
    )
    assert confluence_mod.adx is orig_conf_adx
    assert confluence_mod.rsi is orig_conf_rsi
    assert indicators_mod.adx is orig_ind_adx
    assert indicators_mod.rsi is orig_ind_rsi

# -- 9. harness reachability (card b3b3be87) ----------------------------------

def test_confluence_constructs_and_evaluates_via_harness_path():
    """Construct kz-adx-v5 THROUGH the harness construction path and evaluate.

    A direct class instantiation proves nothing about the harness fix
    (tautology risk): this goes through the same
    ``tournament.harness._build_strategy_instance`` the tournament runner
    uses.  It must return a V2StrategyBase instance carrying a REAL
    V2Config (never None) with the harness symbol passed through, and the
    instance must evaluate over the full synthetic window without raising.
    The confluence adx/rsi cache binding must be reachable from this
    harness-constructed instance via the same
    ``install_strategy_indicator_cache`` entry point the harness uses.
    """
    import random
    from datetime import datetime, timedelta, timezone

    from forex_bot.core.types import Bar
    from tournament.harness import _build_strategy_instance

    strategy = _build_strategy_instance("kz-adx-v5", symbol="XAUUSD")
    assert isinstance(strategy, KillzoneAdxConfluenceStrategy)
    assert isinstance(strategy.config, V2Config)
    assert strategy.config is not None
    assert strategy.config.symbol == "XAUUSD"

    # Deterministic synthetic bars (same pattern as _bars above).
    rng = random.Random(11)  # noqa: S311 — deterministic synthetic bars
    t0 = datetime(2024, 3, 4, 0, 0, tzinfo=timezone.utc)
    px = 2400.0
    bars = []
    for i in range(320):
        px += rng.uniform(-3.0, 3.2)
        bars.append(
            Bar(
                time=t0 + timedelta(minutes=15 * i),
                open=px - 0.5,
                high=px + rng.uniform(0.5, 2.5),
                low=px - rng.uniform(0.5, 2.5),
                close=px,
            )
        )

    cache, restorer, summary = install_strategy_indicator_cache(
        strategy, "kz-adx-v5-harness-reachability"
    )
    assert summary.skipped == [], (
        "confluence cache binding not reachable from harness instance: "
        + repr(summary.skipped)
    )
    patched = {(m, a) for m, a in summary.patched}
    assert (
        "forex_bot.factory.templates.indicators",
        "adx",
    ) in patched, "confluence adx cache binding missing: " + repr(summary.patched)
    assert (
        "forex_bot.factory.templates.indicators",
        "rsi",
    ) in patched, "confluence rsi cache binding missing: " + repr(summary.patched)

    evaluated = 0
    window: list[Bar] = []
    try:
        for bar in bars:
            window.append(bar)
            cache.advance_bar(bar)
            state = MarketState(bars=window, current_session=SessionType.LONDON)
            # Evaluate over every bar; the important assertion is that NO bar
            # raises (pre-fix, config=None made _signal raise AttributeError
            # on pip_size(None.symbol) as soon as _signal fired).
            strategy.evaluate(state)
            evaluated += 1
    finally:
        restorer.__exit__(None, None, None)
    assert evaluated == len(bars) and evaluated >= 1
