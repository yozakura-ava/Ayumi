"""Card ae0fe149 — ladder rung r_multiple FX mis-scale (cross-symbol quote fan-out).

Live defect D1 (2026-12-06, broker deal export truth): ladder_rungs on FX
symbols recorded r_multiple ~34808..365099 where the true slice R is
-0.2..+0.5. Root cause: ``ForwardTestEngine._ladder_on_tick`` handed the
tick's bid/ask to EVERY ladder-managed position, so a USDJPY tick priced a
GBPUSD position (implied fill 3750.87 for USDJPY, 3655.25 for GBPUSD).

Pins:
  (1) FX rung R is delta/risk_dist in CONSISTENT PRICE UNITS — the
      +1.5R fixture (entry 155.0, SL 154.8, fill 155.3) yields +1.5,
      never 34800+;
  (2) XAUUSD geometry is UNCHANGED within 1e-9 (the seam fix must not move
      the previously-sane symbol);
  (3) a tick prices ONLY the positions registered on that symbol — the
      foreign-symbol position is never driven (no rung, no r_multiple);
  (4) a position with NO registered symbol is skipped fail-closed and
      logged loudly (never priced off a foreign quote);
  (5) symbol comparison is separator/case insensitive.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from adapters.ctrader.forward_test_engine import ForwardTestEngine  # noqa: E402
from adapters.ctrader.ladder import (  # noqa: E402
    L2_DEFAULT_CONFIG,
    LadderController,
    unrealized_r,
)


# ── helpers ────────────────────────────────────────────────────────────────


def _controller() -> LadderController:
    """A controller whose slice close always succeeds (so a fired rung
    reaches the pending leg, where r_at_fire is recorded)."""
    return LadderController(
        L2_DEFAULT_CONFIG,
        lambda pid, volume, symbol=None: True,
        lambda pid, sl, tp: True,
    )


def _engine(controller: LadderController) -> ForwardTestEngine:
    """Engine instance built WITHOUT __init__ — only _ladder is touched by
    _ladder_on_tick."""
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._ladder = controller
    return eng


class _Tick:
    def __init__(self, bid: float, ask: float):
        self.bid = bid
        self.ask = ask


# ── 1. FX R scaling: the +1.5R fixture ─────────────────────────────────────


def test_fx_rung_r_multiple_is_plus_one_point_five_r():
    """USDJPY-style fixture: entry 155.0, SL 154.8 (risk 0.2), fill 155.3.

    R = (155.3 - 155.0) / 0.2 = +1.5. The pre-fix production value was
    ~34800..365099 (a FOREIGN symbol's price divided by this risk)."""
    controller = _controller()
    entry, sl = 155.0, 154.8
    risk_dist = abs(entry - sl)
    controller.register(
        "p-usdjpy", entry, risk_dist, "long", 1.0, symbol="USDJPY",
    )
    assert risk_dist == pytest.approx(0.2)

    fired = controller.on_tick({"p-usdjpy": (155.3, 155.31)})
    assert len(fired) == 1

    state = controller.state("p-usdjpy")
    assert state.pending_slice is not None
    assert state.pending_slice["r_at_fire"] == pytest.approx(1.5)

    # Confirm the slice so the rung action (and its r_multiple) is recorded.
    verdict = controller.resolve_close("p-usdjpy", 0.5)
    assert verdict["kind"] == "partial"
    actions = controller.rung_actions("p-usdjpy")
    assert len(actions) == 1
    assert actions[0]["r_multiple"] == pytest.approx(1.5)
    # The broken band is far outside any plausible R — assert it cannot
    # come back through this seam.
    assert abs(actions[0]["r_multiple"]) < 100.0


def test_fx_rung_r_multiple_matches_unrealized_r_exactly():
    """The recorded R IS delta/risk_dist — no scaling, no pip conversion."""
    controller = _controller()
    entry, sl = 1.294845, 1.293845  # GBPUSD-style prices
    risk_dist = abs(entry - sl)
    controller.register("p-gbpusd", entry, risk_dist, "long", 1.0, symbol="GBPUSD")
    fill = 1.296345
    controller.on_tick({"p-gbpusd": (fill, fill + 0.00005)})
    state = controller.state("p-gbpusd")
    assert state.pending_slice["r_at_fire"] == pytest.approx(
        unrealized_r(entry, risk_dist, "long", fill)
    )
    assert state.pending_slice["r_at_fire"] == pytest.approx(1.5)


def test_short_side_r_multiple_uses_fillable_ask():
    """Short positions price off the ASK (design §8.2) — the seam fix must
    not flip the side convention."""
    controller = _controller()
    entry, sl = 155.0, 155.2  # short: SL above entry
    risk_dist = abs(entry - sl)
    controller.register("p-short", entry, risk_dist, "short", 1.0, symbol="USDJPY")
    controller.on_tick({"p-short": (154.68, 154.69)})
    state = controller.state("p-short")
    # short: (entry - ask) / risk = (155.0 - 154.69) / 0.2 = +1.55
    assert state.pending_slice["r_at_fire"] == pytest.approx(1.55)


# ── 2. XAUUSD unchanged within 1e-9 ────────────────────────────────────────


def test_xauusd_geometry_unchanged_within_1e_9():
    """The previously-SANE symbol must not move: same entry/SL/fill →
    same R to 1e-9."""
    controller = _controller()
    entry, sl = 3550.0, 3545.0
    risk_dist = abs(entry - sl)
    controller.register("p-xau", entry, risk_dist, "long", 1.0, symbol="XAUUSD")
    controller.on_tick({"p-xau": (3557.5, 3557.7)})
    state = controller.state("p-xau")
    expected = (3557.5 - entry) / risk_dist
    assert state.pending_slice["r_at_fire"] == pytest.approx(expected, abs=1e-9)
    assert state.pending_slice["r_at_fire"] == pytest.approx(1.5, abs=1e-9)


# ── 3. the seam: a tick prices ONLY its own symbol ───────────────────────


def test_foreign_symbol_tick_does_not_drive_other_symbol_position():
    """THE SEAM (card ae0fe149).

    A USDJPY tick must NOT price the GBPUSD position. Pre-fix the quote
    fanned out to every managed position, which produced the impossible
    implied fills (3655.25 for GBPUSD) and the 34800..365099 R band."""
    controller = _controller()
    # GBPUSD position: entry 1.294845, SL 1.293845 → risk 0.001.
    controller.register(
        "p-gbpusd", 1.294845, 0.001, "long", 1.0, symbol="GBPUSD",
    )
    # USDJPY position: entry 160.9685, SL 160.8685 → risk 0.1.
    controller.register(
        "p-usdjpy", 160.9685, 0.1, "long", 1.0, symbol="USDJPY",
    )

    eng = _engine(controller)
    eng._ladder_on_tick("USDJPY", _Tick(161.065, 161.085))

    # The USDJPY position IS driven by its own tick.
    usd_state = controller.state("p-usdjpy")
    assert usd_state.pending_slice is not None
    assert usd_state.pending_slice["r_at_fire"] == pytest.approx(
        (161.065 - 160.9685) / 0.1
    )

    # The GBPUSD position is NOT driven by the USDJPY quote.
    gbp_state = controller.state("p-gbpusd")
    assert gbp_state.pending_slice is None
    assert gbp_state.rungs_fired == set()
    assert gbp_state.rung_actions == []

    # The counterfactual: the pre-fix fan-out would have priced the GBPUSD
    # position off the USDJPY quote — (161.065 - 1.294845) / 0.001 ≈ 159770,
    # the observed broken band.
    pre_fix_r = unrealized_r(1.294845, 0.001, "long", 161.065)
    assert pre_fix_r > 100000.0


def test_tick_does_not_drive_position_of_other_symbol_via_controller():
    """Same seam, expressed through the controller's own quote map: the
    engine must build a quotes map keyed ONLY by matching symbol."""
    controller = _controller()
    controller.register("a", 1.294845, 0.001, "long", 1.0, symbol="GBPUSD")
    controller.register("b", 160.9685, 0.1, "long", 1.0, symbol="USDJPY")

    captured: list[dict] = []
    original = controller.on_tick

    def _spy(quotes):
        captured.append(dict(quotes))
        return original(quotes)

    controller.on_tick = _spy  # type: ignore[assignment]
    eng = _engine(controller)
    eng._ladder_on_tick("USDJPY", _Tick(161.065, 161.085))

    assert captured, "the engine must call the controller with a quote map"
    assert set(captured[0]) == {"b"}, (
        "only the USDJPY position may be quoted by a USDJPY tick; "
        f"got {sorted(captured[0])}"
    )


def test_same_symbol_positions_are_all_quoted():
    """Two positions on the SAME symbol are both driven (the fix filters by
    symbol, never by position)."""
    controller = _controller()
    controller.register("a", 160.9, 0.1, "long", 1.0, symbol="USDJPY")
    controller.register("b", 160.95, 0.1, "long", 1.0, symbol="USDJPY")
    eng = _engine(controller)
    eng._ladder_on_tick("USDJPY", _Tick(161.065, 161.085))
    assert controller.state("a").pending_slice is not None
    assert controller.state("b").pending_slice is not None


# ── 4. unknown symbol → fail-closed, loud ────────────────────────────────


def test_position_without_symbol_is_skipped_fail_closed_and_logged(caplog):
    """A position with no registered symbol can never be priced off a
    foreign quote. It is skipped and the skip is LOGGED (never silent)."""
    controller = _controller()
    controller.register("p-nosym", 160.9685, 0.1, "long", 1.0, symbol=None)
    eng = _engine(controller)

    with caplog.at_level(logging.WARNING, logger="ayumi.forward_test"):
        eng._ladder_on_tick("USDJPY", _Tick(161.065, 161.085))

    state = controller.state("p-nosym")
    assert state.pending_slice is None
    assert state.rungs_fired == set()
    assert any("NO registered symbol" in rec.message for rec in caplog.records)


# ── 5. symbol comparison is separator/case insensitive ────────────────────


def test_symbol_key_normalization():
    key = ForwardTestEngine._ladder_symbol_key
    assert key("USDJPY") == key("usdjpy") == key("USD/JPY") == key("USD_JPY")
    assert key("XAU_USD") == key("XAUUSD")
    assert key("EURUSD") != key("GBPUSD")
    assert key(None) == ""
    assert key("") == ""


def test_tick_symbol_separator_variant_drives_matching_position():
    """A feed naming the symbol 'USD/JPY' still drives the USDJPY
    position (and only it)."""
    controller = _controller()
    controller.register("a", 1.294845, 0.001, "long", 1.0, symbol="GBPUSD")
    controller.register("b", 160.9685, 0.1, "long", 1.0, symbol="USDJPY")
    eng = _engine(controller)
    eng._ladder_on_tick("USD/JPY", _Tick(161.065, 161.085))
    assert controller.state("b").pending_slice is not None
    assert controller.state("a").pending_slice is None


# ── 6. AC2: the ledger position_id namespace ────────────────────────────


class _FakeBlendRunner:
    def __init__(self):
        self.registered = []

    def make_signal_id(self, signal):
        return "S1"

    def register_position_mapping(self, position_id, signal_id, **kw):
        self.registered.append((position_id, signal_id, kw))


class _Signal:
    strategy_id = "strat"


# The card's cited live defect ids: ledger says 308356352, the sibling
# account's broker export shows 308356341 for the same-timestamp trade.
POSITION_ID = 308356352
DEAL_ORDER_ID = 308356341


def _mapping_engine() -> ForwardTestEngine:
    eng = ForwardTestEngine.__new__(ForwardTestEngine)
    eng._blend_runner = _FakeBlendRunner()
    return eng


def test_mapping_registers_broker_position_id_not_deal_or_order_id():
    """AC2 pin: a fill whose order carries position id 308356352 wires the
    BLEND mapping (and therefore the ledger row's position_id column) to
    the broker POSITION id — never the deal/order id 308356341."""
    eng = _mapping_engine()
    eng._register_blend_position_mapping(_Signal(), POSITION_ID)
    registered = eng._blend_runner.registered
    assert len(registered) == 1
    assert registered[0][0] == str(POSITION_ID)
    assert str(DEAL_ORDER_ID) not in [r[0] for r in registered]


def test_fill_without_position_id_registers_nothing_ledger_facing():
    """AC2 pin: when the broker verdict drops the positionId, the blend
    mapping (ledger position_id column) gets NOTHING — the order-id
    fallback stays in the order/amend namespace only."""
    eng = _mapping_engine()
    # The old seam passed the order-id fallback here; the helper must
    # fail-close on any non-position value the caller might still pass.
    eng._register_blend_position_mapping(_Signal(), None)
    eng._register_blend_position_mapping(_Signal(), 0)
    eng._register_blend_position_mapping(_Signal(), "bk-not-an-int")
    assert eng._blend_runner.registered == []


def test_filled_branches_wire_broker_position_id_not_order_id_fallback():
    """AC2 pin (structural, own file): both synchronous FILLED branches in
    _execute_signal_live must hand the blend mapping the true broker
    positionId (broker_position_id), never the order-id fallback held in
    ``position_id``."""
    src = (
        _PROJECT_ROOT / "src" / "forex_bot" / "adapters" / "ctrader"
        / "forward_test_engine.py"
    ).read_text()
    branches = [m for m in [
        "self._register_blend_position_mapping(\n                signal, broker_position_id, wire_sl=inline_sl, wire_tp=inline_tp\n            )",
        "self._register_blend_position_mapping(signal, broker_position_id)",
    ] if m in src]
    assert len(branches) == 2, (
        "both FILLED branches must wire broker_position_id into the "
        "ledger-facing blend mapping"
    )
