"""Card bdf8f33b — Rin LOWs on ftmo_broker_validation.py close-verify.

Hermetic: fake session + fake imports only. No network, no broker IPC,
no credentials store, no live broker.

Covers:
- LOW-1: an abort inside a round defensively closes every leg already
  opened in that round (no half-open validation position survives).
- LOW-2: the _daemon_positions ImportError path is LOUD (raises, naming
  the failed import) instead of silently falling back to reconcile.
- LOW-3: the even-shape (balanced leg count) requirement is documented
  in the module docstring AND in the CLI help text.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

ftmo = importlib.import_module("ftmo_broker_validation")


@dataclass
class _Leg:
    status: str = "filled"
    fill_price: float = 1.10000
    side: str = "buy"
    volume_lots: float = 0.01
    timestamp: str = "2026-12-06T00:00:00+00:00"
    slippage_pips: float = 0.0
    spread_pips_at_execution: float = 0.0


class FakeSession:
    """Fake validation session — records legs, amends, closes."""

    def __init__(self, *, fail_second_leg: bool = False, amend_ok: bool = True,
                 fail_close_for: set[int] | None = None):
        self._legs: list[_Leg] = []
        self.closed: list[int] = []
        self.amended: list[int] = []
        self.verify_calls: list[list[int]] = []
        self.fail_second_leg = fail_second_leg
        self.amend_ok = amend_ok
        self.fail_close_for = fail_close_for or set()
        self._next_pid = 100001

    async def execute_leg(self, *, pair, side, volume_lots, condition):
        leg = _Leg(side=side, volume_lots=volume_lots)
        self._legs.append(leg)
        pid = self._next_pid
        self._next_pid += 1
        if self.fail_second_leg and len(self._legs) == 2:
            return _Leg(status="rejected", side=side, volume_lots=volume_lots), None
        return leg, pid

    def amend_protective_sl_tp(self, position_id, pair, side, fill_price):
        if not self.amend_ok:
            return False
        self.amended.append(position_id)
        return True

    def close_leg(self, position_id, pair, volume_lots):
        if position_id in self.fail_close_for:
            return False
        self.closed.append(position_id)
        return True

    def close_verify(self, tracked_ids):
        self.verify_calls.append(list(tracked_ids))


# ── LOW-1: half-open-leg abort ────────────────────────────────────────


def test_low1_unfilled_second_leg_closes_first_leg_defensively():
    """A round that aborts on an unfilled second leg closes leg 1."""
    session = FakeSession(fail_second_leg=True)

    with pytest.raises(RuntimeError, match="leg not filled cleanly"):
        asyncio.run(
            ftmo._run_flat_legs(
                session=session, pairs=["EURUSD"], conditions=["low_volatility"],
                orders_per_condition=2,
            )
        )

    # leg 1 (the buy) was opened and MUST have been closed defensively.
    assert session.closed, "half-open leg 1 was not closed on the abort path"
    assert len(session.closed) == 1
    assert session.verify_calls == [], "an aborted round must not close-verify"


def test_low1_amend_failure_closes_open_legs_defensively():
    """A protective-amend failure closes the round's open legs."""
    session = FakeSession(amend_ok=False)

    with pytest.raises(RuntimeError, match="protective SL/TP amend failed"):
        asyncio.run(
            ftmo._run_flat_legs(
                session=session, pairs=["EURUSD"], conditions=["low_volatility"],
                orders_per_condition=2,
            )
        )

    assert session.closed, "amend-failure abort left a half-open leg"
    assert len(session.closed) == 1


def test_low1_failed_close_closes_sibling_leg_defensively():
    """A failed close of leg 1 also closes the still-open sibling leg."""
    # first pid allocated is 100001 (the buy leg)
    session = FakeSession(fail_close_for={100001})

    with pytest.raises(RuntimeError, match="close failed for position"):
        asyncio.run(
            ftmo._run_flat_legs(
                session=session, pairs=["EURUSD"], conditions=["low_volatility"],
                orders_per_condition=2,
            )
        )

    assert 100002 in session.closed, "sibling leg survived the abort path"


def test_low1_odd_shape_refused_before_any_order():
    """An odd per-pair shape is refused BEFORE any leg is opened."""
    session = FakeSession()

    with pytest.raises(RuntimeError, match="odd per-pair order shape"):
        asyncio.run(
            ftmo._run_flat_legs(
                session=session, pairs=["EURUSD"], conditions=["low_volatility"],
                orders_per_condition=3,
            )
        )

    assert session.closed == []
    assert session.amended == []


def test_low1_even_shape_round_closes_both_legs(tmp_path, monkeypatch):
    """Sanity: the happy path still closes both legs and verifies."""
    monkeypatch.setattr(ftmo, "LEDGER_FILE", tmp_path / "validation_ledger.jsonl")
    session = FakeSession()

    asyncio.run(
        ftmo._run_flat_legs(
            session=session, pairs=["EURUSD"], conditions=["low_volatility"],
            orders_per_condition=2,
        )
    )

    assert len(session.closed) == 2
    assert len(session.verify_calls) == 1


# ── LOW-2: loud ImportError fallback ──────────────────────────────────


def test_low2_daemon_positions_import_error_is_loud(monkeypatch):
    """Both client imports failing RAISES — no silent reconcile fallback."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("ctrader_broker") or name.startswith("forex_bot.ctrader_broker"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(RuntimeError) as excinfo:
        ftmo._daemon_positions()

    message = str(excinfo.value)
    assert "ctrader_broker.client" in message
    assert "forex_bot.ctrader_broker.client" in message
    assert "ImportError" in message


def test_low2_read_open_positions_does_not_fall_back_on_import_error(monkeypatch):
    """The ImportError path must not silently route to the reconcile read."""
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("ctrader_broker") or name.startswith("forex_bot.ctrader_broker"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    session = ftmo.FTMOBrokerSession.__new__(ftmo.FTMOBrokerSession)
    session._feed = object()  # noqa: SLF001 — no reconcile fallback allowed

    with pytest.raises(RuntimeError, match="close-verify position read is IMPOSSIBLE"):
        session.read_open_positions()


# ── LOW-3: even-shape documentation ───────────────────────────────────


def test_low3_module_docstring_states_even_shape_requirement():
    doc = ftmo.__doc__ or ""
    assert "even" in doc.lower()
    assert "odd" in doc.lower()
    assert "residual" in doc.lower()


def test_low3_cli_help_states_even_shape_requirement(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["ftmo_broker_validation.py", "--help"])
    with pytest.raises(SystemExit):
        ftmo.parse_args()
    out = capsys.readouterr().out
    assert "even" in out.lower()
    assert "odd" in out.lower()
