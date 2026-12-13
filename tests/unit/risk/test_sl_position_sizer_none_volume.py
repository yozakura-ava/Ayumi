"""AC6 (card 882bb953): reconcile_with_broker must treat UNKNOWN volume as UNKNOWN.

A broker position whose ``volume``/``volume_lots`` is ``None`` (unproven
lot size, ``volume_lots_proven=False``) must be refused as UNKNOWN —
skipped with a WARNING — never coerced to 0.0 lots, which would register
ZERO RISK into the sizer's open-risk accounting (silent under-count).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from risk.sl_position_sizer import SLPositionSizer


@dataclass
class _UnprovenPos:
    """account_state.Position-shaped read: volume_lots None, unproven."""

    position_id: str
    symbol: str
    volume_lots: Optional[float]
    volume_lots_proven: bool
    entry_price: float = 1.1000
    sl: Optional[float] = 1.0900


def _sizer() -> SLPositionSizer:
    return SLPositionSizer(
        account_balance=100_000.0,
        risk_per_trade_pct=0.005,
        daily_risk_cap_pct=0.03,
    )


class TestReconcileUnknownVolume:
    def test_none_volume_is_refused_not_zero_risk(self, caplog):
        """volume_lots=None → UNKNOWN refusal: no seeded row, no 0.0 risk."""
        sizer = _sizer()
        pos = _UnprovenPos(
            position_id="pos-unproven-1",
            symbol="EURUSD",
            volume_lots=None,
            volume_lots_proven=False,
        )

        with caplog.at_level(logging.WARNING, logger="risk.sl_position_sizer"):
            result = sizer.reconcile_with_broker([pos])

        # No 0.0-risk row registered.
        assert len(sizer.open_positions) == 0
        assert result["after_count"] == 0
        assert result["seeded_count"] == 0
        assert result["after_open_risk"] == 0.0
        # The read is reported as refused/unknown, not silently absorbed.
        assert "pos-unproven-1" in result["missing_position_ids"]
        # Typed refusal surfaced as WARNING.
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("UNKNOWN volume" in r.getMessage() for r in warnings)

    def test_proven_volume_is_still_registered(self):
        """Regression: a proven, non-None volume still seeds normally."""
        sizer = _sizer()
        pos = _UnprovenPos(
            position_id="pos-proven-1",
            symbol="EURUSD",
            volume_lots=2.5,
            volume_lots_proven=True,
            entry_price=1.1000,
            sl=1.0900,
        )

        result = sizer.reconcile_with_broker([pos])

        assert result["seeded_count"] == 1
        assert "seeded_pos-proven-1" in sizer.open_positions
        assert result["after_open_risk"] > 0.0
        assert "pos-proven-1" not in result["missing_position_ids"]
