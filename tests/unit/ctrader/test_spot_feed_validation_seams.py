"""Unit tests for OpenApiSpotFeed validation-path adapter seams (card 0f35965c).

Covers the two seams the ftmo_broker_validation live loop calls directly
and the seam preflight (``validate_live_seams``) audits via hasattr:

- ``get_last_price(symbol)`` — bid/ask/timestamp dict from the tick cache,
  None when no tick has arrived (read-only).
- ``send_market_order(symbol, side, volume_lots)`` — consumer-side gated
  market order: argument-shape refusal, 0.01-lot micro cap (CB2 posture,
  scripts/verify_demo_execution.py precedent), duck-typed RiskAuthority
  gate (fail-closed on exception), delegation to the sanctioned
  ``send_order`` surface, FILLED/REJECTED journaling.

SESSION GATE: mock-only, zero network, zero contact with any live account.
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Ensure src/forex_bot is importable (same pattern as test_close_position_conversion.py)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "forex_bot"))

from adapters.ctrader.models import OrderStatus, OrderType, TradeDirection
from adapters.ctrader.open_api_spot_feed import (
    _SEAM_JOURNAL_MAXLEN,
    _SEAM_MAX_MARKET_LOTS,
    OpenApiSpotFeed,
)
from adapters.ctrader.protocols import Tick


# ---------------------------------------------------------------------------
# Fixtures / seams
# ---------------------------------------------------------------------------


def make_feed(*, ticks: dict | None = None) -> OpenApiSpotFeed:
    """OpenApiSpotFeed via __new__ bypass (house fixture pattern)."""
    feed = OpenApiSpotFeed.__new__(OpenApiSpotFeed)
    feed._lock = threading.Lock()
    feed._ticks = ticks or {}
    feed._risk_authority = None
    feed._seam_journal = None  # lazy-init path exercised
    return feed


class _Recorder:
    """Records send_order delegations; returns a canned terminal order."""

    def __init__(self, order):
        self.order = order
        self.calls: list[tuple] = []

    def __call__(self, symbol, direction, order_type, volume, *, comment=""):
        self.calls.append((symbol, direction, order_type, volume, comment))
        return self.order


def _filled_order(**over):
    fields = {
        "status": OrderStatus.FILLED,
        "order_id": "oid-1",
        "position_id": 4242,
        "filled_price": 1.10011,
        "reason": None,
        "comment": "",
    }
    fields.update(over)
    return SimpleNamespace(**fields)


NOW = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# get_last_price
# ---------------------------------------------------------------------------


class TestGetLastPrice:
    def test_returns_bid_ask_timestamp_dict_from_live_tick(self):
        feed = make_feed(ticks={"EURUSD": Tick("EURUSD", 1.10001, 1.10005, NOW)})
        price = feed.get_last_price("EURUSD")
        assert price == {"bid": 1.10001, "ask": 1.10005, "timestamp": NOW}
        assert price["ask"] - price["bid"] == pytest.approx(0.00004)

    def test_none_when_no_tick_has_arrived(self):
        feed = make_feed(ticks={})
        assert feed.get_last_price("EURUSD") is None

    def test_symbol_normalization_matches_get_tick(self):
        feed = make_feed(ticks={"EURUSD": Tick("EURUSD", 1.1, 1.2, NOW)})
        assert feed.get_last_price("EUR/USD") == {
            "bid": 1.1,
            "ask": 1.2,
            "timestamp": NOW,
        }


# ---------------------------------------------------------------------------
# send_market_order — refusal gates (fail-closed, no broker mutation)
# ---------------------------------------------------------------------------


class TestSendMarketOrderRefusals:
    def _feed_with_recorder(self, order=None):
        feed = make_feed()
        recorder = _Recorder(order or _filled_order())
        feed.send_order = recorder
        return feed, recorder

    def test_micro_cap_refuses_before_broker_mutation(self):
        feed, recorder = self._feed_with_recorder()
        ok = feed.send_market_order("EURUSD", "buy", 0.02)
        assert ok is False
        assert recorder.calls == []  # nothing reached the broker path
        rows = feed.seam_journal()
        assert len(rows) == 1
        assert rows[0]["status"] == "REJECTED"
        assert "micro cap" in rows[0]["reason"]
        assert str(_SEAM_MAX_MARKET_LOTS) in rows[0]["reason"]

    def test_micro_cap_boundary_0_01_is_allowed_through(self):
        feed, recorder = self._feed_with_recorder()
        ok = feed.send_market_order("EURUSD", "buy", 0.01)
        assert ok is True
        assert len(recorder.calls) == 1

    def test_invalid_side_refused(self):
        feed, recorder = self._feed_with_recorder()
        assert feed.send_market_order("EURUSD", "long", 0.01) is False
        assert recorder.calls == []
        assert feed.seam_journal()[0]["status"] == "REJECTED"

    def test_side_is_case_insensitive(self):
        feed, recorder = self._feed_with_recorder()
        assert feed.send_market_order("EURUSD", "SELL", 0.01) is True
        assert recorder.calls[0][1] is TradeDirection.SHORT

    def test_zero_negative_and_nan_volume_refused(self):
        feed, recorder = self._feed_with_recorder()
        for bad in (0, -0.01, float("nan"), None, "0.01"):
            assert feed.send_market_order("EURUSD", "buy", bad) is False, bad
        assert recorder.calls == []
        assert len(feed.seam_journal()) == 5

    def test_lazy_journal_init_without_init_bypass_leak(self):
        feed = make_feed()
        feed._seam_journal = None
        assert feed.send_market_order("EURUSD", "buy", 0.5) is False
        rows = feed.seam_journal()
        assert len(rows) == 1
        assert len(feed._seam_journal) <= _SEAM_JOURNAL_MAXLEN


# ---------------------------------------------------------------------------
# send_market_order — RiskAuthority gate
# ---------------------------------------------------------------------------


class TestSendMarketOrderRiskGate:
    def test_risk_authority_refusal_journals_gate_and_never_submits(self):
        feed = make_feed()
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder
        decision = SimpleNamespace(
            allowed=False, gate="GATE_TRADES_PER_DAY", reason="cap reached (fake)"
        )
        feed.set_risk_authority(SimpleNamespace(check=lambda **kw: decision))

        assert feed.send_market_order("EURUSD", "buy", 0.01) is False
        assert recorder.calls == []
        row = feed.seam_journal()[0]
        assert row["status"] == "REJECTED"
        assert row["gate"] == "GATE_TRADES_PER_DAY"
        assert "cap reached" in row["reason"]

    def test_risk_authority_exception_fails_closed(self):
        feed = make_feed()
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder

        def boom(**kw):  # noqa: ARG001 — gate fault
            raise RuntimeError("risk provider fault (fake)")

        feed.set_risk_authority(SimpleNamespace(check=boom))
        assert feed.send_market_order("EURUSD", "buy", 0.01) is False
        assert recorder.calls == []
        row = feed.seam_journal()[0]
        assert row["gate"] == "risk_authority_exception"
        assert "RuntimeError" in row["reason"]

    def test_risk_authority_approval_passes_through_to_send_order(self):
        feed = make_feed()
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder
        decision = SimpleNamespace(allowed=True, gate=None, reason="all gates passed")
        seen: dict = {}

        def check(**kw):
            seen.update(kw)
            return decision

        feed.set_risk_authority(SimpleNamespace(check=check))
        assert feed.send_market_order("EURUSD", "buy", 0.01) is True
        assert seen["symbol"] == "EURUSD"
        assert seen["tf"] == 1
        assert len(recorder.calls) == 1


# ---------------------------------------------------------------------------
# send_market_order — delegation + terminal journaling
# ---------------------------------------------------------------------------


class TestSendMarketOrderDelegation:
    def test_filled_order_delegates_market_path_and_journals_fill(self):
        feed = make_feed()
        order = _filled_order()
        recorder = _Recorder(order)
        feed.send_order = recorder

        assert feed.send_market_order("EURUSD", "buy", 0.01) is True
        symbol, direction, order_type, volume, comment = recorder.calls[0]
        assert symbol == "EURUSD"
        assert direction is TradeDirection.LONG
        assert order_type is OrderType.MARKET
        assert volume == pytest.approx(0.01)
        row = feed.seam_journal()[0]
        assert row["status"] == "FILLED"
        assert row["order_id"] == "oid-1"
        assert row["position_id"] == 4242
        assert row["filled_price"] == 1.10011

    def test_sell_maps_to_short_direction(self):
        feed = make_feed()
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder
        assert feed.send_market_order("EURUSD", "sell", 0.01) is True
        assert recorder.calls[0][1] is TradeDirection.SHORT

    def test_rejected_terminal_order_journals_reason_and_returns_false(self):
        feed = make_feed()
        order = _filled_order(
            status=OrderStatus.REJECTED,
            order_id="oid-2",
            position_id=None,
            filled_price=None,
            reason="MARGIN",
        )
        recorder = _Recorder(order)
        feed.send_order = recorder
        assert feed.send_market_order("EURUSD", "sell", 0.01) is False
        row = feed.seam_journal()[0]
        assert row["status"] == "REJECTED"
        assert row["reason"] == "MARGIN"

    def test_pending_after_timeout_returns_false_and_stays_journal_visible(self):
        """Non-FILLED non-REJECTED terminal-odd state (broker-reply timeout):
        returns False (script records a reject) but journals the odd status
        so the late-fill registry path stays auditable."""
        feed = make_feed()
        order = _filled_order(status=OrderStatus.PENDING)
        recorder = _Recorder(order)
        feed.send_order = recorder
        assert feed.send_market_order("EURUSD", "buy", 0.01) is False
        row = feed.seam_journal()[0]
        assert row["status"] == "PENDING"

    def test_comment_passthrough_capped_by_send_order_contract(self):
        feed = make_feed()
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder
        feed.send_market_order("EURUSD", "buy", 0.01, comment="ftmo-validation")
        assert recorder.calls[0][4] == "ftmo-validation"


# ---------------------------------------------------------------------------
# Cross-check: the seam preflight's audited names exist on the real class
# ---------------------------------------------------------------------------


class TestSeamPreflightContract:
    def test_required_seams_exist_on_real_feed_class(self):
        # Mirrors validate_live_seams' hasattr audit without importing the
        # script module (keeps this file adapter-scoped).
        assert hasattr(OpenApiSpotFeed, "get_last_price")
        assert hasattr(OpenApiSpotFeed, "send_market_order")

    def test_volume_calc_lots_path_is_per_symbol_not_fx_assumed(self):
        """Guard the design decision: the seam judges LOTS, and per-symbol
        conversion happens inside send_order -> lots_to_volume (never the
        script-side lots*100_000 FX assumption this card removed)."""
        feed = make_feed()
        feed._volume_calc = MagicMock()
        feed._volume_calc.lots_to_volume = MagicMock(return_value=1000)
        recorder = _Recorder(_filled_order())
        feed.send_order = recorder
        feed.send_market_order("XAUUSD", "buy", 0.01)
        assert recorder.calls[0][3] == pytest.approx(0.01)  # lots, not units
