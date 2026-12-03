"""Card bd99ac11 — BrokerSpotFeed.reconcile_positions is a READ-ONLY
positions snapshot: lock test refuses write-order IPC strings in its
source, and parse round-trips mirror the session_owner positions payload.
"""

from __future__ import annotations

import ast
import inspect
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: E402


# --- Lock test: the source of reconcile_positions must contain ZERO
# write-order calls ---------------------------------------------------------

_FORBIDDEN = [
    "send-order",
    "amend-position",
    "close-position",
    "close_position",
    "amend_sl_tp",
    "new_order",
]


def _reconcile_positions_source() -> str:
    src = inspect.getsource(BrokerSpotFeed.reconcile_positions)
    return textwrap.dedent(src)


def test_reconcile_positions_source_has_no_write_order_calls() -> None:
    """inspect/ast parse of reconcile_positions refuses any write-order token."""
    src = _reconcile_positions_source()
    tree = ast.parse(src)
    assert tree is not None  # valid, parseable Python
    for token in _FORBIDDEN:
        assert token not in src, f"write-order token {token!r} in reconcile_positions"
    # The ONLY wire request issued is the sanctioned read: `positions`.
    requested = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "request"
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }
    assert requested == {"positions"}


# --- Parse round-trips vs the real session_owner positions payload shape ---
# Payload rows (session_owner._position_to_dict keys): position_id, symbol,
# side, volume_lots, entry_price, sl, tp, unrealized_pnl, open_time.

_SAMPLE_SNAPSHOT = {
    "count": 2,
    "positions": [
        {
            "position_id": 12345,
            "symbol": "EURUSD",
            "side": "BUY",
            "volume_lots": 0.5,
            "entry_price": 1.0842,
            "sl": 1.0800,
            "tp": 1.0950,
            "unrealized_pnl": -12.5,
            "open_time": "2026-12-03T10:00:00+00:00",
        },
        {
            "position_id": 67890,
            "symbol": "XAUUSD",
            "side": "SELL",
            "volume_lots": 0.1,
            "entry_price": 2641.20,
            "sl": None,
            "tp": None,
            "unrealized_pnl": 3.0,
            "open_time": None,
        },
    ],
}


def _make_feed(account_id=42) -> BrokerSpotFeed:
    feed = BrokerSpotFeed(
        symbols=["EURUSD"],
        account_id=account_id,
        client_factory=lambda **_kw: MagicMock(),
    )
    feed._client = MagicMock()
    feed._client.request.return_value = _SAMPLE_SNAPSHOT
    return feed


def test_reconcile_positions_parses_session_owner_payload() -> None:
    feed = _make_feed()
    rows = feed.reconcile_positions()
    assert len(rows) == 2
    first, second = rows
    assert first["position_id"] == 12345
    assert first["symbol"] == "EURUSD"
    assert first["direction"] == "LONG"  # BUY side normalized
    assert first["volume"] == 0.5
    assert first["entry_price"] == 1.0842
    assert first["stop_loss"] == 1.0800
    assert first["take_profit"] == 1.0950
    assert second["direction"] == "SHORT"  # SELL side normalized
    assert second["stop_loss"] is None
    assert second["take_profit"] is None
    # Same position shape OpenApiSpotFeed.reconcile exposes downstream.
    expected_keys = {
        "position_id",
        "symbol",
        "direction",
        "volume",
        "entry_price",
        "stop_loss",
        "take_profit",
    }
    assert set(first) == expected_keys
    assert set(second) == expected_keys


def test_reconcile_positions_issues_read_only_positions_request() -> None:
    feed = _make_feed(account_id=7)
    feed.reconcile_positions()
    feed._client.request.assert_called_once_with(
        "positions", {"account_id": 7}, timeout_s=30.0
    )


def test_reconcile_positions_empty_and_disconnected() -> None:
    feed = _make_feed()
    feed._client.request.return_value = {"count": 0, "positions": []}
    assert feed.reconcile_positions() == []
    feed._client = None
    assert feed.reconcile_positions() == []
