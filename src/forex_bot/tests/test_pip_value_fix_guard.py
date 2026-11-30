"""Guard harness for the pip-value measurement fix (card 06cfc9e4).

Two layers:

1. **Worked-example pins** — the numbers from the diagnosis table:
   engine paths must resolve the cTrader pip *size* per symbol, and the
   canonical monetary path must hold at two different JPY rates.
2. **Grep-style guard** — fails if any of the engine files routed through
   the canonical lookup reintroduces the hardcoded price heuristic
   (``price >= 50 -> 0.01`` style branches or ``0.0001 if`` ternaries).

Pure-Python and deterministic; no broker calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from backtest.pip_value import compute_pip_value
from core.pip import PipCalculator

# Files whose measurement path was routed through the canonical lookup in
# card 06cfc9e4. Any price-heuristic pattern reappearing here is a
# regression. (runner.py / fill_model.py / walk_forward_runner.py /
# vaps_engine.py are KNOWN follow-ups — do not add them here until fixed.)
_GUARDED_FILES = [
    "backtest/types.py",
    "backtest/simple_engine.py",
    "backtest/enhanced_engine.py",
    "adapters/ctrader/forward_test_engine.py",
]

_HEURISTIC_PATTERNS = [
    "price >= 50",
    "price >= 50.0",
    "0.0001 if",
    "entry_price < 50",
    "entry < 50",
    "price>50",
    "price>=1",
]


def _src_dir() -> Path:
    here = Path(__file__).resolve()
    # src/forex_bot/tests/... -> src/forex_bot
    return here.parents[1]


# ---------------------------------------------------------------------------
# 1. Worked examples — pip SIZE via the engine lookup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "symbol", "expected"),
    [
        (1.08, "EURUSD", 0.0001),
        (1.27, "GBPUSD", 0.0001),
        (150.0, "USDJPY", 0.01),
        (110.0, "USDJPY", 0.01),  # pip size is rate-independent
        (2000.0, "XAUUSD", 0.1),  # the original bug: heuristic gave 0.01
        (2000.0, "GOLD", 0.1),
        (40_000.0, "BTCUSD", 1.0),
    ],
)
def test_engine_pip_size_symbol_aware(price: float, symbol: str, expected: float) -> None:
    assert PipCalculator.pip_size(price, symbol) == pytest.approx(expected)


def test_engine_pip_size_no_symbol_falls_back_to_legacy() -> None:
    # Legacy heuristic preserved for symbol-less callers (documented SUSPECT).
    assert PipCalculator.pip_size(150.0, None) == pytest.approx(0.01)
    assert PipCalculator.pip_size(1.08, None) == pytest.approx(0.0001)


def test_engine_pip_size_unrecognised_symbol_uses_canonical_default() -> None:
    # pip_value_for_symbol() does not raise for unknown names — it returns the
    # canonical forex default. That default must win over the legacy heuristic.
    assert PipCalculator.pip_size(150.0, "NOT_A_SYMBOL_XYZ") == pytest.approx(0.0001)


def test_engine_pip_size_empty_symbol_falls_back() -> None:
    # Only an actual ValueError (empty symbol) reaches the legacy fallback.
    assert PipCalculator.pip_size(150.0, "  ") == pytest.approx(0.01)


# ---------------------------------------------------------------------------
# 1b. Worked examples — monetary pip VALUE via the canonical path
# ---------------------------------------------------------------------------


def test_usdjpy_pip_value_at_two_rates() -> None:
    """1 lot, 1 pip: ¥1000 → $6.67 @150 and $9.09 @110."""
    rates_150 = {"JPY": {"USD": 1.0 / 150.0}}
    rates_110 = {"JPY": {"USD": 1.0 / 110.0}}
    assert compute_pip_value("USDJPY", "USD", 1.0, rates=rates_150) == pytest.approx(1000.0 / 150.0)
    assert compute_pip_value("USDJPY", "USD", 1.0, rates=rates_110) == pytest.approx(1000.0 / 110.0)


def test_xauusd_pip_value() -> None:
    # 0.1 pip × 100 oz = $10 per pip per lot (NOT $1 — the heuristic's 0.01).
    assert compute_pip_value("XAUUSD", "USD", 1.0) == pytest.approx(10.0)


def test_btcusd_pip_value() -> None:
    assert compute_pip_value("BTCUSD", "USD", 1.0) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 1c. Forward-test fallback defaults come from canonical metadata
# ---------------------------------------------------------------------------


def test_forward_fallback_defaults_from_symbol_metadata() -> None:
    """The forward-test engine's no-feed fallback must not be 0.0001/10.0 for gold."""
    from adapters.ctrader.models import get_symbol_info

    info = get_symbol_info("XAUUSD")
    assert info.pip_size == pytest.approx(0.1)
    assert info.pip_value_per_lot == pytest.approx(10.0)  # 0.1 × 100 oz

    jpy = get_symbol_info("USDJPY")
    assert jpy.pip_size == pytest.approx(0.01)


# ---------------------------------------------------------------------------
# 2. Grep-style guard against reintroduced price heuristics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", _GUARDED_FILES)
def test_no_hardcoded_price_heuristic(rel_path: str) -> None:
    src = (_src_dir() / rel_path).read_text(encoding="utf-8")
    for pattern in _HEURISTIC_PATTERNS:
        assert pattern not in src, (
            f"hardcoded pip heuristic {pattern!r} reappeared in {rel_path} "
            f"— route through core.pip.PipCalculator.pip_size / "
            f"utils.pip_value.pip_value_for_symbol instead (card 06cfc9e4)"
        )
