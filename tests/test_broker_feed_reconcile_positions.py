"""Card bd99ac11 — BrokerSpotFeed.reconcile_positions is a READ-ONLY
positions snapshot: lock test refuses write-order IPC strings in its
source, and parse round-trips mirror the session_owner positions payload.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import inspect
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT / "src" / "forex_bot"))

from adapters.ctrader.broker_feed_adapter import BrokerSpotFeed  # noqa: E402
from ctrader_broker.session_owner import BrokerSessionOwner  # noqa: E402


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
    assert first["direction"] == "long"  # BUY side normalized
    assert first["side"] == "BUY"  # raw side kept
    assert first["open_time"] == "2026-12-03T10:00:00+00:00"
    assert first["volume"] == 0.5
    assert first["entry_price"] == 1.0842
    assert first["stop_loss"] == 1.0800
    assert first["take_profit"] == 1.0950
    assert second["direction"] == "short"  # SELL side normalized
    assert second["stop_loss"] is None
    assert second["take_profit"] is None
    # Same position shape OpenApiSpotFeed.reconcile exposes downstream.
    expected_keys = {
        "position_id",
        "symbol",
        "direction",
        "side",
        "volume",
        "entry_price",
        "stop_loss",
        "take_profit",
        "open_time",
        "volume_lots_proven",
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


# --- Regression (bd99ac11 r3): the LIVE payload carries RAW STRING values
# (session_owner._position_to_dict str()ifies Decimals). Coerce every
# numeric field; one bad row must skip, never fail the whole read. ---

_LIVE_SHAPED_SNAPSHOT = {
    "count": 3,
    "positions": [
        {
            "position_id": "308260372",
            "symbol": "SYMBOL_4",
            "side": "BUY",
            "volume_lots": "0.71",
            "entry_price": "160.791",
            "sl": "160.682",
            "tp": "160.899",
            "unrealized_pnl": "-4.35",
            "open_time": "2026-12-03T09:12:44+00:00",
        },
        {
            "position_id": "308260373",
            "symbol": "SYMBOL_4",
            "side": "SELL",
            "volume_lots": "0.20",
            "entry_price": "160.804",
            "sl": None,
            "tp": "160.901",
            "unrealized_pnl": "1.10",
            "open_time": None,
        },
        {
            "position_id": "not-a-number",
            "symbol": "SYMBOL_4",
            "side": "BUY",
            "volume_lots": "0.10",
            "entry_price": "160.7",
            "sl": "160.6",
            "tp": "160.9",
        },
        {
            "position_id": "308260374",
            "symbol": "SYMBOL_4",
            "side": "BUY",
            "volume_lots": "garbage",
            "entry_price": "160.7",
            "sl": "160.6",
            "tp": "160.9",
        },
    ],
}


def test_reconcile_positions_coerces_live_string_payload() -> None:
    """Live restart 17:37:23Z TypeError regression: strings must come back typed."""
    feed = _make_feed()
    feed._client.request.return_value = _LIVE_SHAPED_SNAPSHOT
    rows = feed.reconcile_positions()
    # Bad position_id row and bad volume row are skipped with a warning.
    assert len(rows) == 2
    first, second = rows
    assert isinstance(first["position_id"], int) and first["position_id"] == 308260372
    assert isinstance(first["volume"], float) and first["volume"] == 0.71
    assert isinstance(first["entry_price"], float) and first["entry_price"] == 160.791
    assert isinstance(first["stop_loss"], float) and first["stop_loss"] == 160.682
    assert isinstance(first["take_profit"], float) and first["take_profit"] == 160.899
    assert first["direction"] == "long"
    assert second["direction"] == "short"
    assert second["stop_loss"] is None  # None stays None
    assert second["take_profit"] == 160.901
    # Seed arithmetic downstream must not raise on these rows.
    for row in rows:
        _ = row["entry_price"] - (row["stop_loss"] or 0.0)  # was the live TypeError
        _ = row["volume"] * 100.0


def test_reconcile_positions_skips_bad_rows_without_failing_read() -> None:
    feed = _make_feed()
    feed._client.request.return_value = {"count": 1, "positions": [{"position_id": "x"}]}
    assert feed.reconcile_positions() == []


def test_reconcile_unknown_keeps_tracking_and_reports_failure() -> None:
    feed = _make_feed()
    feed._running = True
    feed._tracked_positions = {
        99: {
            "order_id": "o99",
            "symbol": "EURUSD",
            "direction": "long",
            "opened_monotonic": 0.0,
        }
    }
    feed._client.request.side_effect = RuntimeError("timeout")

    assert feed._reconcile_once() == []
    assert 99 in feed._tracked_positions
    assert feed._reconcile_failures == 1
    assert "consecutive failures=1" in feed.health_snapshot()["reconcile"]["line"]


def test_reconcile_flat_book_closes_after_grace() -> None:
    feed = _make_feed()
    feed._running = True
    feed._tracked_positions = {
        99: {
            "order_id": "o99",
            "symbol": "EURUSD",
            "direction": "long",
            "opened_monotonic": 0.0,
        }
    }
    feed._client.request.return_value = {"count": 0, "positions": []}

    # One clean absence is fail-closed; only two consecutive absences
    # surface the terminal close.
    assert feed._reconcile_once() == []
    assert 99 in feed._tracked_positions

    payloads = feed._reconcile_once()
    assert [p["position_id"] for p in payloads] == [99]
    assert payloads[0]["reason"] == "reconcile_absent"
    assert 99 not in feed._tracked_positions


def test_session_health_reports_push_cadence_not_request_timeout() -> None:
    owner = object.__new__(BrokerSessionOwner)
    owner._session = None
    owner._lifecycle = SimpleNamespace(expires_at=None)
    owner._halted = False
    owner._halted_reason = None
    owner._positions_read_failures = 2
    owner._config = SimpleNamespace(positions_push_interval_s=5.0)
    owner._account_id = 1
    owner._role = "primary"
    owner._conn_state = SimpleNamespace(
        state=SimpleNamespace(value="disconnected")
    )
    owner._manager = SimpleNamespace(is_fully_operational=False)
    owner._started_at = datetime.now(timezone.utc)

    reconcile = owner.health_snapshot()["checks"]["positions_reconcile"]
    assert reconcile["interval_s"] == 5.0
    assert "cadence=5.0s push + on-demand" in reconcile["line"]
