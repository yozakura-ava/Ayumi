"""Parity tests for the probe-sim helper (card 52594a38).

Fixed price windows with both-in-bar cases on the long AND the short side.
Rule 31: each bound is tested on BOTH sides of the exact threshold — the
identical result raises nothing, any single differing field (booked exit,
exit price, sl_first) raises ParityError.
"""

from __future__ import annotations

import pandas as pd
import pytest

from rsi_v2 import probe_sim
from rsi_v2.probe_sim import ParityError, assert_parity, hand_rolled_simulate


def _bar(open_, high, low, close):
    return {"open": open_, "high": high, "low": low, "close": close}


def _window_long_both_in_bar() -> pd.DataFrame:
    """Entry bar 0 (close 100), bar 1 hits BOTH SL 99 and TP 101."""
    return pd.DataFrame(
        [
            _bar(99.8, 100.1, 99.7, 100.0),
            _bar(100.05, 101.1, 98.9, 100.2),  # both-in-bar: low<=SL, high>=TP
            _bar(100.2, 100.4, 100.0, 100.3),
        ]
    )


def _window_short_both_in_bar() -> pd.DataFrame:
    """Entry bar 0 short (close 100, SL 101, TP 99), bar 1 hits both."""
    return pd.DataFrame(
        [
            _bar(100.2, 100.3, 99.9, 100.0),
            _bar(99.95, 101.1, 98.9, 99.8),  # both-in-bar: high>=SL, low<=TP
            _bar(99.8, 100.0, 99.6, 99.7),
        ]
    )


def test_parity_long_and_short_both_in_bar_green():
    """Identical results raise nothing; production books sl_first at SL."""
    for df, signals in (
        (_window_long_both_in_bar(), [(0, 99.0, 101.0, 1)]),
        (_window_short_both_in_bar(), [(0, 101.0, 99.0, -1)]),
    ):
        assert_parity(df, signals)  # no raise on either side
        prod = probe_sim.run_probe_trades(df, signals)
        assert prod[0]["exit_reason"] == "sl_first"


def test_parity_long_non_both_bar_green():
    """A one-sided exit bar (TP only) also matches production exactly."""
    df = pd.DataFrame(
        [
            _bar(99.8, 100.1, 99.7, 100.0),
            _bar(100.05, 101.2, 99.95, 101.0),  # TP only: low never touches SL
            _bar(101.0, 101.4, 100.8, 101.2),
        ]
    )
    assert_parity(df, [(0, 99.0, 101.0, 1)])
    assert probe_sim.run_probe_trades(df, [(0, 99.0, 101.0, 1)])[0]["exit_reason"] == "tp"


def test_parity_fires_on_defective_short_rule():
    """G1 guard fires: the historical short-side defect diverges from prod."""
    df = _window_short_both_in_bar()
    defective = hand_rolled_simulate(df, [(0, 101.0, 99.0, -1)], short_both_in_bar_exit="tp")
    with pytest.raises(ParityError):
        assert_parity(df, [(0, 101.0, 99.0, -1)], hand_results=defective)


@pytest.mark.parametrize(
    "field,mutate",
    [
        ("booked exit", lambda h: h.update(exit_reason="tp")),
        ("exit price", lambda h: h.update(exit_price=h["exit_price"] + 0.01)),
        ("sl_first", lambda h: h.update(sl_first=False)),
    ],
)
def test_parity_fires_on_any_single_differing_field(field, mutate):
    """Rule 31: one differing field is enough — each raises, naming it."""
    df = _window_long_both_in_bar()
    signals = [(0, 99.0, 101.0, 1)]
    hand = hand_rolled_simulate(df, signals)
    mutate(hand[0])
    with pytest.raises(ParityError) as ei:
        assert_parity(df, signals, hand_results=hand)
    assert field.split()[0] in str(ei.value)
