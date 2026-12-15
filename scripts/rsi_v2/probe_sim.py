"""One trade simulator for every probe (card 52594a38).

Thin helper that DELEGATES to the production simulator
``tournament.harness._simulate_trades`` (imported, never copied) and
stamps every artifact it writes with a helper marker: a constant plus the
sha256 of ``src/tournament/harness.py``.

``assert_parity()`` runs a hand-rolled exit rule against the production
simulator on a caller-supplied price window and raises on any difference
in booked exit (``exit_reason``), exit price or ``sl_first`` — so a probe
cannot drift from production without the parity guard firing.

Card 52594a38. ``src/tournament/harness.py`` is read-only for this card.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from tournament.harness import _simulate_trades  # production simulator, imported

#: Marker stamped into every artifact this helper writes and scanned by
#: probe_lineage. Artifacts citing a probe without this marker are refused.
HELPER_MARKER = "ayumi-rsi-probe-sim-helper-v1"

#: Production harness file the sha pin covers (relative to the repo root).
HARNESS_REL = "src/tournament/harness.py"

_SHORT_DEFECT_DEFAULT = "sl_first"  # correct default; defect variants must opt in


def repo_root() -> Path:
    """The Ayumi repository root (this module lives in <root>/scripts/rsi_v2)."""
    return Path(__file__).resolve().parents[2]


def harness_sha256() -> str:
    """sha256 of the production harness (the pin the marker carries)."""
    return hashlib.sha256((repo_root() / HARNESS_REL).read_bytes()).hexdigest()


def stamp() -> dict:
    """The helper stamp attached to every artifact this helper writes."""
    return {"helper_marker": HELPER_MARKER, "harness_sha256": harness_sha256()}


def run_probe_trades(df, signals, **sim_kwargs):
    """Delegate to the production simulator. Never re-implements it."""
    return _simulate_trades(df, signals, **sim_kwargs)


def write_stamped_artifact(path, payload: dict) -> Path:
    """Write ``payload`` as JSON, stamped with :func:`stamp`.

    Writes ONLY the path the caller names — probe/evidence trees outside
    that explicit path are never touched.
    """
    stamped = {"stamp": stamp(), "payload": payload}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(stamped, indent=2, sort_keys=True), encoding="utf-8")
    return p


def hand_rolled_simulate(df, signals, *, short_both_in_bar_exit: str = _SHORT_DEFECT_DEFAULT):
    """An independent exit-rule walker used ONLY to check parity.

    Must stay a faithful, rule-for-rule reimplementation of the production
    exit ladder: long SL-if-low<=sl / TP-if-high>=tp, short SL-if-high>=sl /
    TP-if-low<=tp, both-in-bar books ``sl_first`` at the SL price
    (worst-case), ``max_bars_held`` closes at the bar open, open trades at
    end of data close at the last close. Entry is the signal bar's close,
    matching production.

    ``short_both_in_bar_exit`` exists so the parity guard can be exercised
    against the historical short-side defect class (hand-rolled probes
    diverging from production on the short both-in-bar case, e.g. exiting
    at ``"tp"``).
    """
    max_bars_held = 100
    pending: list[dict] = []
    out: list[dict] = []

    def _close(trade: dict, exit_price: float, reason: str, held: int) -> None:
        out.append(
            {
                "entry_bar": trade["entry_bar"],
                "entry_price": trade["entry_price"],
                "sl_price": trade["sl_price"],
                "tp_price": trade["tp_price"],
                "direction": trade["direction"],
                "exit_reason": reason,
                "exit_price": exit_price,
                "sl_first": reason == "sl_first",
                "bars_held": held,
            }
        )

    n = len(df)
    for i in range(n):
        opens = float(df["open"].iloc[i])
        highs = float(df["high"].iloc[i])
        lows = float(df["low"].iloc[i])
        next_pending: list[dict] = []
        for trade in pending:
            held = i - trade["entry_bar"]
            if held >= max_bars_held:
                _close(trade, opens, "max_hold", held)
                continue
            if trade["direction"] == 1:
                if lows <= trade["sl_price"] and highs >= trade["tp_price"]:
                    _close(trade, trade["sl_price"], "sl_first", held)
                elif lows <= trade["sl_price"]:
                    _close(trade, trade["sl_price"], "sl", held)
                elif highs >= trade["tp_price"]:
                    _close(trade, trade["tp_price"], "tp", held)
                else:
                    next_pending.append(trade)
            else:
                both = highs >= trade["sl_price"] and lows <= trade["tp_price"]
                if both and short_both_in_bar_exit == "tp":
                    # Historical short-side defect class: booking the best
                    # case instead of the worst case on the both-in-bar bar.
                    _close(trade, trade["tp_price"], "tp", held)
                elif both:
                    _close(trade, trade["sl_price"], "sl_first", held)
                elif highs >= trade["sl_price"]:
                    _close(trade, trade["sl_price"], "sl", held)
                elif lows <= trade["tp_price"]:
                    _close(trade, trade["tp_price"], "tp", held)
                else:
                    next_pending.append(trade)
        pending = next_pending
        for bar_idx, sl_price, tp_price, direction in signals:
            if bar_idx != i:
                continue
            pending.append(
                {
                    "entry_bar": i,
                    "entry_price": float(df["close"].iloc[i]),
                    "sl_price": float(sl_price),
                    "tp_price": float(tp_price),
                    "direction": int(direction),
                }
            )

    last_close = float(df["close"].iloc[-1])
    for trade in pending:
        held = (n - 1) - trade["entry_bar"]
        _close(trade, last_close, "eod", held)
    return out


class ParityError(AssertionError):
    """Raised when the hand-rolled rule and production disagree."""


def assert_parity(df, signals, *, hand_results=None, **sim_kwargs) -> None:
    """Compare the hand-rolled rule against production on ``df``/``signals``.

    Compares per trade: booked exit (``exit_reason``), exit price (for
    production, derived exactly from ``pnl_fraction_gross`` — no cost model
    is supplied) and the ``sl_first`` flag. Raises :class:`ParityError`
    naming the first differing field. The GUARD is the raise: removing it
    (or diverging the hand rule) must turn the parity suite red.
    """
    if hand_results is None:
        hand_results = hand_rolled_simulate(df, signals)
    prod = run_probe_trades(df, signals, **sim_kwargs)
    risk_per_trade = sim_kwargs.get("risk_per_trade", 0.005)
    if len(prod) != len(hand_results):
        raise ParityError(
            f"trade count differs: production={len(prod)} hand={len(hand_results)}"
        )
    for k, (p, h) in enumerate(zip(prod, hand_results, strict=True)):
        entry = h["entry_price"]
        sl_distance = abs(entry - h["sl_price"])
        exit_price_prod = entry + (p["pnl_fraction_gross"] / risk_per_trade) * sl_distance * h["direction"]
        checks = (
            ("booked exit", p["exit_reason"], h["exit_reason"]),
            ("exit price", exit_price_prod, h["exit_price"]),
            ("sl_first", p["exit_reason"] == "sl_first", h["sl_first"]),
        )
        for field, pv, hv in checks:
            if field == "exit price":
                ok = abs(float(pv) - float(hv)) <= 1e-9 * max(1.0, abs(float(pv)))
            else:
                ok = pv == hv
            if not ok:
                raise ParityError(
                    f"parity divergence at trade {k} (entry_bar={h['entry_bar']}): "
                    f"{field}: production={pv!r} hand={hv!r}"
                )
