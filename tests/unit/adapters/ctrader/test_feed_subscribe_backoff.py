"""Card dae76d21 — BrokerSpotFeed subscribe bounded exponential backoff.

T0 2026-11-29 03:15Z: broker + roster restarted in one systemctl command;
the roster's first subscribe attempt raced the broker's cold start and
fail-closed the roster. Card 3ebc5f12 added bounded retry (flat 6 × 5 s =
30 s); card dae76d21 upgrades that to exponential backoff (5→10→20→40→60
capped at 60 s, 8 attempts ≈ 255 s budget) with a test-injectable sleep
seam so these tests run instantly.

Covers:
  * subscribe succeeding on the Nth attempt issues exactly N−1 retries
    with the expected exponential schedule (via the injected fake sleep);
  * immediate success performs zero sleeps;
  * exhaustion after the bounded attempts keeps the CURRENT loud
    fail-closed semantics (start() False, connection_failed, no raise);
  * broker PROTOCOL refusal still fails loud immediately, no retries;
  * constructor defaults unchanged (no trading-path behavior change).
"""

from __future__ import annotations

from types import SimpleNamespace

from adapters.ctrader.broker_feed_adapter import (
    _SUBSCRIBE_ATTEMPTS,
    _SUBSCRIBE_RETRY_BASE_DELAY_S,
    _SUBSCRIBE_RETRY_MAX_DELAY_S,
    BrokerSpotFeed,
    _subscribe_retry_delay_s,
)
from ctrader_broker.errors import BrokerError, BrokerProtocolError


class FlakySubscribeClient:
    """Fake BrokerFeedClient whose subscribe fails N times then succeeds."""

    def __init__(self, fail_times: int, exc_factory=BrokerError):
        self._fail_times = fail_times
        self._exc_factory = exc_factory
        self.subscribe_calls = 0
        self.client_id = 11
        self.closed = False

    def __call__(self, **kwargs):
        return self

    def subscribe(self, channels, symbols=None, *, account_id=None):
        self.subscribe_calls += 1
        if self.subscribe_calls <= self._fail_times:
            raise self._exc_factory(f"transient failure #{self.subscribe_calls}")
        return {"client_id": self.client_id}

    def request(self, method, params=None, *, timeout_s=None):
        return {"accounts_held": [], "accounts": {}}

    def close(self):
        self.closed = True


class BackoffRecorder:
    """Injected sleep seam: records delays instead of sleeping."""

    def __init__(self):
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def _feed(client, sleep) -> BrokerSpotFeed:
    return BrokerSpotFeed(
        ["EUR/USD", "GBP/USD"],
        client_factory=client,
        reconcile_interval_s=0.0,
        sleep=sleep,
    )


def test_backoff_schedule_values():
    """5 → 10 → 20 → 40 → 60, capped at 60 thereafter."""
    assert _subscribe_retry_delay_s(1) == 5.0
    assert _subscribe_retry_delay_s(2) == 10.0
    assert _subscribe_retry_delay_s(3) == 20.0
    assert _subscribe_retry_delay_s(4) == 40.0
    assert _subscribe_retry_delay_s(5) == 60.0
    assert _subscribe_retry_delay_s(6) == 60.0
    assert _SUBSCRIBE_RETRY_BASE_DELAY_S == 5.0
    assert _SUBSCRIBE_RETRY_MAX_DELAY_S == 60.0


def test_subscribe_succeeds_on_nth_attempt_exact_retries():
    client = FlakySubscribeClient(fail_times=3)
    sleeper = BackoffRecorder()
    feed = _feed(client, sleeper)

    assert feed.start() is True
    assert client.subscribe_calls == 4          # 3 failures + 1 success
    assert sleeper.delays == [5.0, 10.0, 20.0]  # exactly N−1 retries
    assert feed.is_running is True


def test_immediate_success_zero_retries():
    client = FlakySubscribeClient(fail_times=0)
    sleeper = BackoffRecorder()
    feed = _feed(client, sleeper)

    assert feed.start() is True
    assert client.subscribe_calls == 1
    assert sleeper.delays == []


def test_exhaustion_fail_closed_loud():
    client = FlakySubscribeClient(fail_times=_SUBSCRIBE_ATTEMPTS + 5)
    sleeper = BackoffRecorder()
    feed = _feed(client, sleeper)

    assert feed.start() is False
    assert client.subscribe_calls == _SUBSCRIBE_ATTEMPTS  # bounded
    expected = [_subscribe_retry_delay_s(a) for a in range(1, _SUBSCRIBE_ATTEMPTS)]
    assert sleeper.delays == expected
    assert feed.is_running is False
    # same fail-closed semantics as today: no exception past start(),
    # connection_failed stamped, client reference dropped
    assert feed._client is None
    assert feed._connection_failed is True


def test_protocol_refusal_not_retried():
    client = FlakySubscribeClient(fail_times=99, exc_factory=BrokerProtocolError)
    sleeper = BackoffRecorder()
    feed = _feed(client, sleeper)

    assert feed.start() is False
    assert client.subscribe_calls == 1   # no retries on protocol refusal
    assert sleeper.delays == []
    assert feed._connection_failed is True


def test_constructor_defaults_unchanged():
    """No trading-path change: defaults identical without the new seam."""
    client = FlakySubscribeClient(fail_times=0)
    feed = BrokerSpotFeed(
        ["EUR/USD"],
        client_factory=client,
        reconcile_interval_s=0.0,
    )
    assert feed._sleep is not None
    assert feed.start() is True
    assert client.subscribe_calls == 1
