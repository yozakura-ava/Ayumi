"""Parity tests for the probe-sim helper (card 52594a38).

Fixed price windows with both-in-bar cases on the long AND the short side.
Rule 31: each bound is tested on BOTH sides of the exact threshold — the
identical result raises nothing, any single differing field (booked exit,
exit price, sl_first) raises ParityError.

The window is a duck-typed DataFrame (mapping column -> object with
``.iloc`` list indexing), the only surface ``tournament.harness.
_simulate_trades`` and the hand-rolled rule read — so the parity suite
runs under any python3 without pandas.
"""

from __future__ import annotations

import hashlib

import pytest
from rsi_v2 import probe_sim
from rsi_v2.probe_sim import ParityError, assert_parity, hand_rolled_simulate


class _Col:
    def __init__(self, values):
        self._values = values
        self.iloc = values


class FixedWindow:
    """Duck-typed OHLC frame: ``df['open'].iloc[i]`` / ``len(df)`` only."""

    def __init__(self, rows):
        self._cols = {
            "open": _Col([r[0] for r in rows]),
            "high": _Col([r[1] for r in rows]),
            "low": _Col([r[2] for r in rows]),
            "close": _Col([r[3] for r in rows]),
        }

    def __getitem__(self, name):
        return self._cols[name]

    def __len__(self):
        return len(self._cols["open"].iloc)


def _window_long_both_in_bar():
    """Entry bar 0 (close 100), bar 1 hits BOTH SL 99 and TP 101."""
    return FixedWindow(
        [
            (99.8, 100.1, 99.7, 100.0),
            (100.05, 101.1, 98.9, 100.2),  # both-in-bar: low<=SL, high>=TP
            (100.2, 100.4, 100.0, 100.3),
        ]
    )


def _window_short_both_in_bar():
    """Entry bar 0 short (close 100, SL 101, TP 99), bar 1 hits both."""
    return FixedWindow(
        [
            (100.2, 100.3, 99.9, 100.0),
            (99.95, 101.1, 98.9, 99.8),  # both-in-bar: high>=SL, low<=TP
            (99.8, 100.0, 99.6, 99.7),
        ]
    )


def test_stamped_artifact_carries_marker_and_harness_sha(tmp_path):
    """Every written artifact carries the marker + harness sha256 pin."""
    path = tmp_path / "artifacts" / "probe-artifact.json"
    probe_sim.write_stamped_artifact(path, {"cycle": "unit-test"})
    import json

    stamped = json.loads(path.read_text(encoding="utf-8"))
    assert stamped["stamp"]["helper_marker"] == probe_sim.HELPER_MARKER
    harness = probe_sim.repo_root() / probe_sim.HARNESS_REL
    assert stamped["stamp"]["harness_sha256"] == hashlib.sha256(harness.read_bytes()).hexdigest()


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
    df = FixedWindow(
        [
            (99.8, 100.1, 99.7, 100.0),
            (100.05, 101.2, 99.95, 101.0),  # TP only: low never touches SL
            (101.0, 101.4, 100.8, 101.2),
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
