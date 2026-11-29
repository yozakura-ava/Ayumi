"""Unit tests: shared-connection borrow API on ConnectionManager (card 8254eefb).

Covers the single-connection invariant (Owner ruling 2026-11-15T13:21Z):
- the engine registers THE market session client;
- a second registration (competing login) is refused — SharedConnectionError;
- borrowers get the engine-owned client object, never a new session;
- borrow with no engine-owned session refuses (never a fallback login);
- release/idempotency/ownership guards + thread-safety;
- borrow registry coexists with the existing role/health machinery.
"""

import sys
import threading
from pathlib import Path

import pytest

# Ensure src/forex_bot is importable (repo convention; pythonpath also set
# in pytest.ini — this header keeps the file runnable standalone).
_SRC = str(Path(__file__).resolve().parents[3] / "src" / "forex_bot")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from adapters.ctrader.connection_manager import (
    ConnectionBorrow,
    ConnectionManager,
    SharedConnectionError,
)
from adapters.ctrader.connection_state import (
    ConnectionState,
    ConnectionStateManager,
)


class _FakeFeed:
    """Stand-in for the engine-owned market client (object identity only)."""

    def __init__(self, name: str = "feed"):
        self.name = name


@pytest.fixture
def manager() -> ConnectionManager:
    return ConnectionManager()  # no metrics log path → no background thread


# ── registration + competing-session refusal ─────────────────────────────────


def test_register_then_borrow_returns_engine_owned_client(manager):
    feed = _FakeFeed("engine-feed")
    manager.register_market_client(feed, owner="engine-live-writer")
    borrowed = manager.borrow_market_client("collector")
    assert borrowed is feed, "borrow must hand out the SAME engine-owned object"


def test_second_registration_refused(manager):
    manager.register_market_client(_FakeFeed("first"), owner="engine-live-writer")
    with pytest.raises(SharedConnectionError) as excinfo:
        manager.register_market_client(_FakeFeed("second"), owner="rogue")
    assert "second login refused" in str(excinfo.value)
    assert "engine-live-writer" in str(excinfo.value)


def test_borrow_without_registered_client_refuses(manager):
    with pytest.raises(SharedConnectionError) as excinfo:
        manager.borrow_market_client("collector")
    assert "refusing to open a second cTrader login" in str(excinfo.value)


def test_borrow_refusal_does_not_create_registry_entry(manager):
    with pytest.raises(SharedConnectionError):
        manager.borrow_market_client("collector")
    assert manager.market_borrows == {}
    assert manager.has_market_client is False


# ── borrow bookkeeping ────────────────────────────────────────────────────────


def test_repeat_borrow_same_borrower_is_idempotent(manager):
    feed = _FakeFeed()
    manager.register_market_client(feed, owner="engine")
    first = manager.borrow_market_client("collector")
    second = manager.borrow_market_client("collector")
    assert first is second is feed
    borrows = manager.market_borrows
    assert set(borrows) == {"collector"}
    assert isinstance(borrows["collector"], ConnectionBorrow)
    assert borrows["collector"].client is feed


def test_release_market_borrow_idempotent(manager):
    manager.register_market_client(_FakeFeed(), owner="engine")
    manager.borrow_market_client("collector")
    manager.release_market_borrow("collector")
    manager.release_market_borrow("collector")  # no-op, no raise
    assert manager.market_borrows == {}


def test_unregister_clears_registry_and_refuses_borrows(manager):
    feed = _FakeFeed()
    manager.register_market_client(feed, owner="engine-live-writer")
    manager.borrow_market_client("collector")
    manager.unregister_market_client(owner="engine-live-writer")
    assert manager.has_market_client is False
    assert manager.market_borrows == {}
    with pytest.raises(SharedConnectionError):
        manager.borrow_market_client("collector")


def test_unregister_owner_mismatch_refused(manager):
    manager.register_market_client(_FakeFeed(), owner="engine-live-writer")
    with pytest.raises(SharedConnectionError) as excinfo:
        manager.unregister_market_client(owner="collector")
    assert "is not the session owner" in str(excinfo.value)
    assert manager.has_market_client is True


def test_unregister_without_owner_allowed(manager):
    manager.register_market_client(_FakeFeed(), owner="engine")
    manager.unregister_market_client()
    assert manager.has_market_client is False


def test_rebind_after_clean_shutdown_allowed(manager):
    """Engine restart path: clean unregister then new registration succeeds."""
    manager.register_market_client(_FakeFeed("old"), owner="engine")
    manager.unregister_market_client(owner="engine")
    new_feed = _FakeFeed("new")
    manager.register_market_client(new_feed, owner="engine-live-writer")
    assert manager.borrow_market_client("collector") is new_feed


# ── concurrency ───────────────────────────────────────────────────────────────


def test_concurrent_borrows_all_get_same_client(manager):
    """8 concurrent borrows: every borrow succeeds and hands out THE SAME
    engine-owned client; N distinct borrower ids leave N registry entries.

    Deterministic by construction (CI rework for run 43725281846, which
    failed ``assert 1 == 8`` here): borrower ids are the thread's INDEX,
    never ``threading.get_ident()``. CPython recycles the idents of exited
    detached threads (docs: "thread identifiers may be recycled when a
    thread exits and another thread is created"), so on a loaded CI runner
    the old ident-derived ids could collide, collapsing the registry to one
    key although every borrow had succeeded. Index ids make the
    distinct-key expectation exact; joins are bounded and there are no
    sleeps, so no assertion depends on scheduling or timing.
    """
    feed = _FakeFeed()
    manager.register_market_client(feed, owner="engine")
    n_borrowers = 8
    seen: list[object] = []
    errors: list[Exception] = []

    def _borrow(index: int) -> None:
        try:
            seen.append(manager.borrow_market_client(f"borrower-{index}"))
        except Exception as exc:  # pragma: no cover — collected below
            errors.append(exc)

    threads = [
        threading.Thread(target=_borrow, args=(i,), name=f"borrower-{i}")
        for i in range(n_borrowers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive(), f"{t.name} did not finish — borrow path hung"

    # Assert the SEMANTIC outcome, not thread-arrival bookkeeping.
    assert errors == [], f"every borrow must succeed, got: {errors}"
    assert len(seen) == n_borrowers, "all borrows must complete"
    assert all(client is feed for client in seen), (
        "every completing borrow must receive THE SAME engine-owned client object"
    )
    # Distinct ids by construction -> exactly one registry entry per borrower.
    assert len(manager.market_borrows) == n_borrowers


def test_same_borrower_id_from_different_threads_is_idempotent(manager):
    """Registry keys are borrower IDs, not threads: identical ids collapse to
    one idempotent entry, whatever the interleaving.

    Pins the mechanism behind CI run 43725281846's ``assert 1 == 8``
    (``threading.get_ident()`` recycling under load made 8 concurrent
    borrows share one id) as deliberately-correct behavior, asserted
    deterministically via an explicit shared id instead of relying on
    whether a platform recycles idents.
    """
    feed = _FakeFeed()
    manager.register_market_client(feed, owner="engine")
    n_threads = 8
    returned: list[object] = []
    errors: list[Exception] = []

    def _borrow() -> None:
        try:
            returned.append(manager.borrow_market_client("shared-borrower"))
        except Exception as exc:  # pragma: no cover — collected below
            errors.append(exc)

    threads = [threading.Thread(target=_borrow, name=f"t-{i}") for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive(), f"{t.name} did not finish — borrow path hung"

    assert errors == []
    assert len(returned) == n_threads
    assert all(client is feed for client in returned)
    # One borrower id = one idempotent registry entry, last borrow wins.
    assert set(manager.market_borrows) == {"shared-borrower"}
    assert manager.market_borrows["shared-borrower"].client is feed


def test_concurrent_registration_race_single_winner(manager):
    """Two threads racing register_market_client: exactly one wins, one refused."""
    results: list[str] = []
    refusals: list[SharedConnectionError] = []

    def _register(owner: str) -> None:
        try:
            manager.register_market_client(_FakeFeed(owner), owner=owner)
            results.append(owner)
        except SharedConnectionError as exc:
            refusals.append(exc)

    threads = [
        threading.Thread(target=_register, args=("engine-live-writer",)),
        threading.Thread(target=_register, args=("rogue-collector",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1, "exactly one registration may win the slot"
    assert len(refusals) == 1
    assert "second login refused" in str(refusals[0])
    assert manager.has_market_client is True


# ── coexistence with role/health machinery ───────────────────────────────────


def test_borrow_registry_coexists_with_role_registration(manager):
    market_state = ConnectionStateManager(name="spot_feed")
    trade_state = ConnectionStateManager(name="trade_client")
    manager.register("market_data", market_state)
    manager.register("trade_execution", trade_state)
    feed = _FakeFeed()
    manager.register_market_client(feed, owner="engine-live-writer")

    assert manager.borrow_market_client("collector") is feed
    assert manager.get_connection_state("market_data") is ConnectionState.DISCONNECTED
    health = manager.get_health()
    assert health.market_data.role.value == "market_data"

    market_state.transition_to(ConnectionState.CONNECTING, reason="dial")
    market_state.transition_to(ConnectionState.CONNECTED, reason="tcp up")
    market_state.transition_to(ConnectionState.APP_AUTHENTICATING, reason="app auth")
    market_state.transition_to(ConnectionState.ACCT_AUTHENTICATING, reason="acct auth")
    market_state.transition_to(ConnectionState.AUTHENTICATED, reason="auth ok")
    # Only market_data is authenticated; trade_execution is still down, so
    # the SplitBrainGate stays shut — borrow is INDEPENDENT of gate state.
    assert manager.is_fully_operational is False
    assert manager.get_connection_state("market_data") is ConnectionState.AUTHENTICATED
    # Borrow still resolves to the engine-owned client regardless of state.
    assert manager.borrow_market_client("collector-2") is feed
