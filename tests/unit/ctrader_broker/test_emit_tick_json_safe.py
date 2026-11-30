"""Card 49ede470 round 2 — emit_tick is datetime-safe JSON; routing counters.

Live evidence (2026-11-18, broker journal 20:53:10Z): spot events arrive and
reach ``drain_events``, but ``emit_tick`` passed a raw ``ts: datetime`` into
``FeedHub.fanout`` → ``protocol.encode_event`` → ``json.dumps``, which raised
``TypeError: Object of type datetime is not JSON serializable`` and dropped
EVERY tick ("queued feed event failed — dropped (loud)"). ``emit_bar`` was
already datetime-safe; ``emit_tick`` now mirrors it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from adapters.ctrader.protocols import SessionState
from adapters.ctrader.session import cTraderSession
from ctrader_broker.config import BrokerConfig
from ctrader_broker.session_owner import BrokerSessionOwner
from ctrader_broker.protocol import encode_event

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

# ── Fixtures (mirrors test_session_owner.py) ───────────────────────────────


@pytest.fixture
def make_owner(tmp_path: Path):
    def _make(session) -> BrokerSessionOwner:
        store = MagicMock()
        store.get.return_value = SimpleNamespace(
            client_id="c", client_secret="s",
            access_token="t", refresh_token="r",
            account_id=ACCT_SLOT_A, trader_login=ACCT_SLOT_A, expires_at=None,
        )
        lifecycle = MagicMock()
        lifecycle.expires_at = datetime.now(timezone.utc) + timedelta(days=20)
        lifecycle.ensure_valid.return_value = "t"
        return BrokerSessionOwner(
            BrokerConfig(root=tmp_path, reconnect_base_s=0.05, reconnect_cap_s=0.2),
            session_factory=lambda: session,
            credential_store=store,
            token_lifecycle=lifecycle,
        )
    return _make


def drain(owner: BrokerSessionOwner) -> None:
    owner.drain_events()


# ── emit_tick datetime-safety ──────────────────────────────────────────────


def test_emit_tick_iso_encodes_datetime_ts(make_owner):
    """A dict tick with datetime ts must survive fanout JSON encoding."""
    owner = make_owner(SimpleNamespace())
    frames: list[bytes] = []
    owner._hub = SimpleNamespace(
        fanout=lambda event, data, symbol=None, account_id=None: frames.append(
            encode_event(event, data)
        )
    )
    ts = datetime(2026, 11, 18, 20, 53, 10, tzinfo=timezone.utc)
    owner.emit_tick({"symbol": "XAUUSD", "ts": ts, "bid": 2640.1, "ask": 2640.5})
    drain(owner)
    assert frames, "tick was dropped — emit_tick not datetime-safe"
    payload = json.loads(frames[0].decode("utf-8"))
    assert payload["data"]["ts"] == "2026-11-18T20:53:10+00:00"
    assert payload["data"]["symbol"] == "XAUUSD"


def test_emit_tick_iso_encodes_object_tick(make_owner):
    """Attribute-style tick (SimpleNamespace) with datetime ts also encodes."""
    owner = make_owner(SimpleNamespace())
    frames: list[bytes] = []
    owner._hub = SimpleNamespace(
        fanout=lambda event, data, symbol=None, account_id=None: frames.append(
            encode_event(event, data)
        )
    )
    ts = datetime(2026, 11, 18, 21, 0, 0, tzinfo=timezone.utc)
    owner.emit_tick(
        SimpleNamespace(symbol="BTCUSD", ts=ts, bid=97000.0, ask=97010.0)
    )
    drain(owner)
    assert frames, "object tick was dropped — emit_tick not datetime-safe"
    payload = json.loads(frames[0].decode("utf-8"))
    assert payload["data"]["ts"] == "2026-11-18T21:00:00+00:00"
    assert payload["data"]["bid"] == 97000.0


def test_emit_tick_string_ts_unchanged(make_owner):
    """Non-datetime payloads pass through untouched (no behavior change)."""
    owner = make_owner(SimpleNamespace())
    frames: list[bytes] = []
    owner._hub = SimpleNamespace(
        fanout=lambda event, data, symbol=None, account_id=None: frames.append(
            encode_event(event, data)
        )
    )
    owner.emit_tick({"symbol": "EURUSD", "ts": "2026-11-18T20:00:00+00:00",
                     "bid": 1.08, "ask": 1.0801})
    drain(owner)
    payload = json.loads(frames[0].decode("utf-8"))
    assert payload["data"]["ts"] == "2026-11-18T20:00:00+00:00"


# ── payloadType routing counters (a23dd0dd §8 invariant) ──────────────────


def _new_session() -> cTraderSession:
    return cTraderSession(
        token_lifecycle=MagicMock(),
        credential_store=MagicMock(),
    )


def test_counters_wire_and_callback_split():
    s = _new_session()
    seen: list[int] = []
    s.register_message_handler(211, seen.append)
    msg = SimpleNamespace(payloadType=211)
    s._on_message(None, msg)
    s._on_message(None, msg)
    s._on_message(None, SimpleNamespace(payloadType=999))  # no handler wired
    summary = s.message_counter_summary()
    assert summary[211] == (2, 2)   # wire==2, handler callbacks==2
    assert summary[999] == (1, 0)   # wire-only ⇒ registration problem
    assert len(seen) == 2
    # Permanent invariant logging must not raise and must include both counts.
    s.log_message_counters("after subscribe_market_data")


def test_counter_summary_empty_before_traffic():
    s = _new_session()
    assert s.message_counter_summary() == {}
