"""Card 21f19906 — bridge ``deals-history`` RPC (dispatcher + client).

Stub-feed ONLY (card fence; mirrors test_fetch_trendbars.py): every test
here runs against an in-process stub broker / stub deals_fn seam fixture.
NEVER the live broker, NEVER the live store, NEVER a second cTrader
session (RULE #1 — the single-session rule under test is exactly why
these fixtures exist).

Covered surfaces (milestone M1 — RPC):
  * protocol: ``deals-history`` is a legal METHODS entry; parse_request
    accepts it; MAX_DEALS_PER_PAGE is pinned.
  * client: ``BrokerClient.deals_history`` auto-paging against the wire
    contract (protocol.py docstring, card 21f19906) — happy path,
    multi-page merge, KEYSET cursor (executed_ms, deal_id) with same-ms
    straddle coverage, error-envelope mapping, paging-contract
    violations, per-call budget, timeout narrowing.
  * dispatcher: session_owner.build_dispatcher routes ``deals-history``
    per the wire contract — exact payload key set, keyset cursor
    derivation, shape errors E_BAD_REQUEST, session-down/unwired
    E_NOT_CONNECTED, out-of-window drop + defensive ordering (stub
    deals_fn seam, in-process fakes).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest.mock import MagicMock

import pytest
from adapters.ctrader.protocols import SessionState
from ctrader_broker import protocol
from ctrader_broker.client import BrokerClient
from ctrader_broker.config import BrokerConfig
from ctrader_broker.errors import (
    BrokerBadRequestError,
    BrokerNotConnectedError,
    BrokerProtocolError,
    BrokerUnavailableError,
)
from ctrader_broker.session_owner import BrokerSessionOwner

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)


# ── Stub broker (stateful; one request per connection, like the real client) ─


class StubBroker:
    """In-process unix-socket broker stub answering via a handler fn.

    Same contract as the test_fetch_trendbars stub: ``handler(method,
    params) -> dict`` returns the RESULT payload; return
    ``{"__error__": (code, message)}`` for an error envelope.
    """

    def __init__(self, sock_path: Path, handler: Callable[[str, dict], dict]) -> None:
        self.seen: list[tuple[str, dict]] = []
        self._handler = handler
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(4)
        self._srv.settimeout(0.25)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if b"\n" not in buf:
                    continue
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                method = str(req.get("method"))
                params = req.get("params") or {}
                self.seen.append((method, params))
                result = self._handler(method, params)
                if isinstance(result, dict) and "__error__" in result:
                    code, message = result["__error__"]
                    frame = {"v": 1, "id": req.get("id", "c1"), "ok": False,
                             "error": {"code": code, "message": message}}
                else:
                    frame = {"v": 1, "id": req.get("id", "c1"), "ok": True,
                             "result": result}
                try:
                    conn.sendall((json.dumps(frame) + "\n").encode("utf-8"))
                except OSError:
                    pass  # client gave up (timeout) — normal, not a stub bug

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=2)


def deal(deal_id: int, executed_ms: int, *, position_id: int = 1,
         price: float = 3551.5) -> dict:
    """One wire-shape deal row (exact keys the server contract serves)."""
    return {
        "deal_id": deal_id,
        "order_id": deal_id * 10,
        "position_id": position_id,
        "volume": 1_700_000,  # wire convention: 1/100 units (0.17 lots)
        "filled_volume": 1_700_000,
        "symbol_id": 2864,
        "created_ms": executed_ms - 50,
        "executed_ms": executed_ms,
        "last_update_ms": executed_ms,
        "execution_price": price,
        "trade_side": "BUY",
        "deal_status": "FILLED",
        "margin_rate": 0.0,
        "commission": -35,
        "base_to_usd_conversion_rate": 1.0,
        "money_digits": 2,
        "close_position_detail": None,
    }


def deals_page(deals: list[dict], *, has_more: bool,
               next_from_ms: int | None, next_deal_id: int | None,
               as_of: str = "2026-11-27T21:00:00Z") -> dict:
    return {
        "from_ms": deals[0]["executed_ms"] if deals else 0,
        "to_ms": deals[-1]["executed_ms"] if deals else 0,
        "deals": deals, "count": len(deals),
        "has_more": has_more,
        "next_from_ms": next_from_ms, "next_deal_id": next_deal_id,
        "as_of": as_of,
    }


def serve_page(all_deals: list[dict], start: int, end: int, limit: int,
               cursor_deal_id: int | None) -> dict:
    """The SERVER half of the frozen contract (what our dispatcher does):
    window-filter, KEYSET-filter strictly after (start, cursor_deal_id),
    order by (executed_ms, deal_id), truncate to limit, has_more =
    truncated-away rows exist, next key = LAST KEPT row's key."""
    window = sorted(
        (
            d for d in all_deals
            if start <= d["executed_ms"] <= end
            and not (
                cursor_deal_id is not None
                and (d["executed_ms"], d["deal_id"]) <= (start, cursor_deal_id)
            )
        ),
        key=lambda d: (d["executed_ms"], d["deal_id"]),
    )
    kept = window[:limit]
    has_more = len(window) > limit
    if has_more:
        return deals_page(kept, has_more=True,
                          next_from_ms=kept[-1]["executed_ms"],
                          next_deal_id=kept[-1]["deal_id"])
    return deals_page(kept, has_more=False, next_from_ms=None, next_deal_id=None)


# ── Protocol surface ─────────────────────────────────────────────────────────


def test_deals_history_in_protocol_methods() -> None:
    assert "deals-history" in protocol.METHODS
    method, params, _req_id = protocol.parse_request(
        b'{"v":1,"id":"c1","method":"deals-history",'
        b'"params":{"from_ms":0,"to_ms":100}}\n'
    )
    assert method == "deals-history"
    assert params == {"from_ms": 0, "to_ms": 100}


def test_page_cap_pinned() -> None:
    # Frame-budget discipline (protocol.py comment): a deals page (rows
    # with close_position_detail are the fat ones) must never trip
    # MAX_MESSAGE_BYTES — the cap is pinned well under it.
    assert protocol.MAX_DEALS_PER_PAGE == 100


# ── Client: auto-paging over the wire contract ───────────────────────────────


def test_client_deals_history_single_page(tmp_path) -> None:
    rows = [deal(1, 100), deal(2, 300), deal(3, 500)]
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: deals_page(rows, has_more=False, next_from_ms=None,
                                next_deal_id=None),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        res = client.deals_history(0, 9999)
    finally:
        stub.close()
    assert stub.seen == [(
        "deals-history",
        {"from_ms": 0, "to_ms": 9999, "limit": protocol.MAX_DEALS_PER_PAGE},
    )]
    assert res["count"] == 3
    assert res["pages"] == 1
    assert [d["deal_id"] for d in res["deals"]] == [1, 2, 3]
    assert res["as_of"] == "2026-11-27T21:00:00Z"


def test_client_deals_history_autopages_and_merges(tmp_path) -> None:
    all_rows = [deal(i, 100 * i, price=3550.0 + i) for i in range(1, 6)]

    def handler(method: str, params: dict) -> dict:
        assert method == "deals-history"
        return serve_page(all_rows, params["from_ms"], params["to_ms"],
                          params["limit"], params.get("cursor_deal_id"))

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        res = client.deals_history(0, 10_000, page_limit=2)
    finally:
        stub.close()
    assert res["pages"] == 3
    assert res["count"] == 5
    assert [d["deal_id"] for d in res["deals"]] == [1, 2, 3, 4, 5]
    # KEYSET cursor: continuation requests replay (from_ms, deal_id).
    keys = [(p["from_ms"], p.get("cursor_deal_id")) for (_m, p) in stub.seen]
    assert keys == [(0, None), (200, 2), (400, 4)]


def test_client_keyset_cursor_same_ms_straddle_not_skipped(tmp_path) -> None:
    """Same-millisecond cluster straddling a page boundary: the KEYSET
    cursor (executed_ms, deal_id) serves every deal exactly once — a
    plain +1ms cursor would silently drop deal 2 here."""
    all_rows = [
        deal(1, 1000),   # page 1 (limit 1) → next key (1000, 1)
        deal(2, 1000),   # same-ms straddler — survives the keyset filter
        deal(3, 2000),   # tail
    ]

    def handler(method: str, params: dict) -> dict:
        return serve_page(all_rows, params["from_ms"], params["to_ms"],
                          params["limit"], params.get("cursor_deal_id"))

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        res = client.deals_history(0, 10_000, page_limit=1)
    finally:
        stub.close()
    assert res["pages"] == 3
    assert res["count"] == 3
    assert [d["deal_id"] for d in res["deals"]] == [1, 2, 3]
    keys = [(p["from_ms"], p.get("cursor_deal_id")) for (_m, p) in stub.seen]
    assert keys == [(0, None), (1000, 1), (1000, 2)]


def test_client_stalled_cursor_violation(tmp_path) -> None:
    # Server keeps serving the SAME rows with has_more + a cursor that
    # does not strictly advance → loud key violation, never an infinite
    # loop.
    rows = [deal(1, 100)]
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: deals_page(rows, has_more=True, next_from_ms=100,
                                next_deal_id=1),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="invalid next key"):
            client.deals_history(0, 9999, page_limit=1)
    finally:
        stub.close()


def test_client_zero_new_page_while_has_more_violation(tmp_path) -> None:
    # Cursor advances but the page carries NO new deals (all duplicates)
    # while has_more=true → loud violation.
    pages = iter([
        deals_page([deal(1, 100)], has_more=True, next_from_ms=100,
                   next_deal_id=1),
        deals_page([deal(1, 100)], has_more=True, next_from_ms=300,
                   next_deal_id=9),
    ])
    stub = StubBroker(tmp_path / "b.sock", lambda m, p: next(pages))
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="zero new deals"):
            client.deals_history(0, 9999, page_limit=1)
    finally:
        stub.close()


def test_client_has_more_false_with_next_key_violation(tmp_path) -> None:
    rows = [deal(1, 100)]
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: deals_page(rows, has_more=False, next_from_ms=100,
                                next_deal_id=1),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="not null"):
            client.deals_history(0, 9999)
    finally:
        stub.close()


def test_client_missing_deals_list_violation(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"from_ms": 0, "to_ms": 9, "count": 0,
                      "has_more": False, "next_from_ms": None,
                      "next_deal_id": None, "as_of": "2026-11-27T21:00:00Z"},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="missing deals list"):
            client.deals_history(0, 9999)
    finally:
        stub.close()


def test_client_out_of_window_deal_violation(tmp_path) -> None:
    rows = [deal(1, 50_000)]  # outside [0, 9999]
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: deals_page(rows, has_more=False, next_from_ms=None,
                                next_deal_id=None),
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="outside requested window"):
            client.deals_history(0, 9999)
    finally:
        stub.close()


def test_client_non_ascending_deal_key_violation(tmp_path) -> None:
    # Page 1 advances the keyset cursor; page 2 serves an OLD unseen
    # deal — regression behind the cursor, loud.
    pages = iter([
        deals_page([deal(1, 1000)], has_more=True, next_from_ms=1000,
                   next_deal_id=1),
        deals_page([deal(0, 500)], has_more=False, next_from_ms=None,
                   next_deal_id=None),
    ])
    stub = StubBroker(tmp_path / "b.sock", lambda m, p: next(pages))
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="non-ascending"):
            client.deals_history(0, 9999)
    finally:
        stub.close()


def test_client_max_pages_guard(tmp_path) -> None:
    # Endless honest advancement (each page has new rows + a strictly
    # advancing key) → the per-call budget stops it, loud.
    counter = {"n": 0}

    def handler(method: str, params: dict) -> dict:
        counter["n"] += 1
        i = counter["n"]
        return deals_page([deal(i, 100 * i)], has_more=True,
                          next_from_ms=100 * i, next_deal_id=i)

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError, match="budget exhausted"):
            client.deals_history(0, 9999, max_pages=3)
    finally:
        stub.close()


def test_client_error_envelope_e_bad_request(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"__error__": ("E_BAD_REQUEST", "to_ms < from_ms")},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.deals_history(100, 0)
    finally:
        stub.close()
    assert excinfo.value.error_code == "E_BAD_REQUEST"


def test_client_error_envelope_e_not_connected(tmp_path) -> None:
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"__error__": ("E_NOT_CONNECTED", "session down")},
    )
    try:
        client = BrokerClient(tmp_path / "b.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.deals_history(0, 100)
    finally:
        stub.close()
    assert excinfo.value.error_code == "E_NOT_CONNECTED"


def test_client_absent_socket_is_unavailable(tmp_path) -> None:
    client = BrokerClient(tmp_path / "missing.sock")
    with pytest.raises(BrokerUnavailableError):
        client.deals_history(0, 9999)


def test_client_timeout_narrows_budget_and_restores(tmp_path) -> None:
    def slow_handler(method: str, params: dict) -> dict:
        time.sleep(0.3)
        return deals_page([], has_more=False, next_from_ms=None,
                          next_deal_id=None)

    stub = StubBroker(tmp_path / "b.sock", slow_handler)
    try:
        client = BrokerClient(tmp_path / "b.sock", timeout_s=5.0)
        with pytest.raises(BrokerUnavailableError):
            client.deals_history(0, 9999, timeout_s=0.05)
        assert client._timeout == 5.0  # constructor budget restored
    finally:
        stub.close()


# ── M1: broker-side dispatcher wiring (session_owner.build_dispatcher) ──────
# In-process fake session + stub deals_fn seam (RULE #1: never a live broker).


class FakeSession:
    """Programmable cTraderSession stand-in (trimmed from test_account_method)."""

    def __init__(self) -> None:
        self._state = SessionState.DISCONNECTED

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def is_operational(self) -> bool:
        return self._state in (SessionState.CONNECTED, SessionState.SUBSCRIBED)

    def connect(self) -> bool:
        self._state = SessionState.CONNECTED
        return True

    def disconnect(self) -> None:
        self._state = SessionState.DISCONNECTED


def make_owner(
    tmp_path: Path,
    session: FakeSession,
    *,
    deals_fn=None,
) -> BrokerSessionOwner:
    config = BrokerConfig(
        root=tmp_path,
        token_check_interval_s=3600.0,
        watch_interval_s=0.05,
        reconnect_base_s=0.05,
        reconnect_cap_s=0.2,
    )
    store = MagicMock()
    store.get.return_value = SimpleNamespace(
        client_id="c", client_secret="s",
        access_token="t", refresh_token="r",
        account_id=ACCT_SLOT_A, trader_login=ACCT_SLOT_A, expires_at=None,
    )
    lifecycle = MagicMock()
    lifecycle.expires_at = datetime.now(timezone.utc)
    lifecycle.ensure_valid.return_value = "t"
    return BrokerSessionOwner(
        config,
        session_factory=lambda: session,
        credential_store=store,
        token_lifecycle=lifecycle,
        deals_fn=deals_fn,
        halt_cb=None,
    )


def drive(owner: BrokerSessionOwner, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        owner.fire_due()
        if owner.stop_requested:
            return
        time.sleep(0.01)


class DealsStub:
    """Wire-shape stub for the session_owner ``deals_fn`` seam.

    Returns the first ``max_rows`` configured rows AS SERVED (no window
    or keyset filtering — the HANDLER owns those invariants); records
    every call.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = list(rows)
        self.calls: list[dict] = []

    def __call__(self, session, from_ms, to_ms, *, max_rows):
        self.calls.append({
            "from_ms": from_ms, "to_ms": to_ms, "max_rows": max_rows,
        })
        return [dict(r) for r in self.rows[:max_rows]]


def _req(**over) -> dict:
    """One valid deals-history request shape; kwargs override fields."""
    params: dict = {"from_ms": 0, "to_ms": 10_000, "limit": 2}
    params.update(over)
    return params


def test_dispatcher_routes_deals_history_contract_payload(tmp_path) -> None:
    rows = [deal(1, 1000), deal(2, 2000), deal(3, 3000), deal(4, 4000)]
    stub = DealsStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("deals-history", _req(limit=2))
    # EXACT key set — no fabricated fields beyond the frozen contract.
    assert set(payload.keys()) == {
        "from_ms", "to_ms",
        "deals", "count", "has_more", "next_from_ms", "next_deal_id", "as_of",
    }
    assert payload["count"] == 2
    assert [d["deal_id"] for d in payload["deals"]] == [1, 2]
    assert payload["has_more"] is True
    # KEYSET cursor = the last kept row's (executed_ms, deal_id) — the
    # client replays it as (from_ms, cursor_deal_id).
    assert payload["next_from_ms"] == 2000
    assert payload["next_deal_id"] == 2
    as_of = datetime.fromisoformat(payload["as_of"])  # real ISO-8601 UTC
    assert as_of.tzinfo is not None
    json.dumps(payload)  # wire-safe: every value JSON-serializable
    # Seam contract: the fn is asked for limit+1 rows (has_more detection).
    assert stub.calls[0]["max_rows"] == 3
    assert stub.calls[0]["from_ms"] == 0 and stub.calls[0]["to_ms"] == 10_000


def test_dispatcher_deals_history_keyset_same_ms_straddle(tmp_path) -> None:
    """Keyset continuation drops rows at-or-before (from_ms,
    cursor_deal_id) and KEEPS same-ms straddlers — and when the page
    budget (max_rows) cannot reach past a same-ms cluster, the walk
    FAILS CLOSED instead of silently losing the rows after it."""
    rows = [deal(1, 1000), deal(2, 1000), deal(3, 2000)]
    stub = FaithfulProviderStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    p1 = d("deals-history", _req(limit=1))
    assert [x["deal_id"] for x in p1["deals"]] == [1]
    assert p1["has_more"] is True
    assert (p1["next_from_ms"], p1["next_deal_id"]) == (1000, 1)
    p2 = d("deals-history", _req(from_ms=1000, cursor_deal_id=1, limit=1))
    assert [x["deal_id"] for x in p2["deals"]] == [2]
    assert p2["has_more"] is True  # FULL prefix (2 of 2) — not complete
    assert (p2["next_from_ms"], p2["next_deal_id"]) == (1000, 2)
    # max_rows=2 is fully consumed by the same-ms pair every time — d3
    # @2000 is unreachable through this page size. Silently reporting
    # has_more=false here would LOSE d3; the guard fails closed.
    with pytest.raises(RuntimeError, match="UNPROVABLE"):
        d("deals-history", _req(from_ms=1000, cursor_deal_id=2, limit=1))
    # A page size whose max_rows clears the cluster converges honestly:
    p3 = d("deals-history", _req(from_ms=1000, cursor_deal_id=2, limit=2))
    assert [x["deal_id"] for x in p3["deals"]] == [3]
    assert p3["has_more"] is True  # FULL prefix (3 of 3) — not complete
    assert (p3["next_from_ms"], p3["next_deal_id"]) == (2000, 3)
    p4 = d("deals-history", _req(from_ms=2000, cursor_deal_id=3, limit=2))
    # Prefix from 2000 = [d3] only — NOT full → tail enumerated; d3 is
    # re-served and keyset-dropped → empty honest terminal page.
    assert p4["deals"] == []
    assert p4["has_more"] is False
    assert p4["next_from_ms"] is None and p4["next_deal_id"] is None


def test_dispatcher_deals_history_exhausts_window_no_more(tmp_path) -> None:
    stub = DealsStub([deal(1, 1000), deal(2, 2000)])
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("deals-history", _req(limit=2))
    assert payload["count"] == 2
    assert payload["has_more"] is False
    assert payload["next_from_ms"] is None  # FROZEN: null when exhausted
    assert payload["next_deal_id"] is None


def test_dispatcher_deals_history_drops_out_of_window_and_sorts(tmp_path) -> None:
    """Seam returns rows outside the window + unsorted → handler drops
    and orders defensively (paging invariants hold regardless of what
    the provider serves)."""
    rows = [deal(3, 3000), deal(1, 1000), deal(9, 99_000), deal(2, 2000)]
    stub = DealsStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()("deals-history", _req(limit=10))
    assert [x["deal_id"] for x in payload["deals"]] == [1, 2, 3]
    assert payload["count"] == 3
    assert payload["has_more"] is False


def test_dispatcher_deals_history_fail_closed_session_down(tmp_path) -> None:
    # Never started: session DISCONNECTED → connected=False → E_NOT_CONNECTED.
    owner = make_owner(tmp_path, FakeSession(), deals_fn=DealsStub([]))
    with pytest.raises(BrokerNotConnectedError):
        owner.build_dispatcher()("deals-history", _req())


def test_dispatcher_deals_history_unwired_transient(tmp_path) -> None:
    # Connected session but no deals source wired → transient config
    # error under the same E_NOT_CONNECTED class (trendbars_fn precedent).
    owner = make_owner(tmp_path, FakeSession(), deals_fn=None)
    owner.start()
    drive(owner, 0.4)
    with pytest.raises(BrokerNotConnectedError):
        owner.build_dispatcher()("deals-history", _req())


def test_dispatcher_deals_history_bad_request_shapes(tmp_path) -> None:
    owner = make_owner(tmp_path, FakeSession(), deals_fn=DealsStub([]))
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    bad_shapes = [
        _req(from_ms=None), _req(from_ms=1.5), _req(from_ms="0"),
        _req(to_ms=True), _req(to_ms=None),
        _req(from_ms=5000, to_ms=1000),
        _req(limit=0), _req(limit=101), _req(limit="2"),
        _req(cursor_deal_id="1"), _req(cursor_deal_id=True),
    ]
    for params in bad_shapes:
        with pytest.raises(BrokerBadRequestError):
            d("deals-history", params)


# ── F2 (Rin r1): maxRows-FAITHFUL provider model + fail-closed guard ────


class FaithfulProviderStub:
    """maxRows-FAITHFUL provider model (Rin r1 F2).

    Unlike DealsStub (which serves rows[:max_rows] of the WHOLE list and
    is therefore NOT maxRows-faithful), this models the real wire
    faithfully: the provider message has NO cursor field, so every call
    returns the first ``max_rows`` rows of the full sorted dataset with
    executed_ms >= from_ms — a PREFIX fetch that knows nothing about the
    deal_id cursor. This is the model under which the large-cluster
    truncation Rin traced actually happens.
    """

    def __init__(self, rows: list[dict]) -> None:
        self.rows = sorted(rows, key=lambda r: (r["executed_ms"], r["deal_id"]))
        self.calls: list[dict] = []

    def __call__(self, session, from_ms, to_ms, *, max_rows):
        self.calls.append({"from_ms": from_ms, "max_rows": max_rows})
        return [
            dict(r) for r in self.rows
            if r["executed_ms"] >= from_ms
        ][:max_rows]


def test_dispatcher_large_same_ms_cluster_fails_closed(tmp_path) -> None:
    """150-deal same-ms cluster, limit=100 (Rin's traced loss, now on a
    maxRows-faithful provider): page 1 serves 100; page 2 re-serves the
    SAME prefix, the keyset drop consumes 100 of 101 rows, survivor
    d101 is served honestly (has_more=true — a clipped page NEVER
    claims completeness); page 3's prefix is fully consumed with ZERO
    survivors — cursor underivable, prefix stuck → FAIL CLOSED
    (loud E_INTERNAL), never a false has_more=false that would read as
    a complete window."""
    rows = [deal(i, 1000) for i in range(1, 151)]
    stub = FaithfulProviderStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    p1 = d("deals-history", _req(from_ms=0, to_ms=10_000, limit=100))
    assert p1["count"] == 100 and p1["has_more"] is True
    assert (p1["next_from_ms"], p1["next_deal_id"]) == (1000, 100)
    p2 = d("deals-history", _req(from_ms=1000, cursor_deal_id=100,
                                 to_ms=10_000, limit=100))
    # Clipped page: the one survivor is served honestly, has_more stays
    # true — never a false-complete.
    assert [x["deal_id"] for x in p2["deals"]] == [101]
    assert p2["has_more"] is True
    assert (p2["next_from_ms"], p2["next_deal_id"]) == (1000, 101)
    with pytest.raises(RuntimeError, match="UNPROVABLE"):
        d("deals-history", _req(from_ms=1000, cursor_deal_id=101,
                                 to_ms=10_000, limit=100))


def test_dispatcher_cluster_fitting_max_rows_also_fails_closed(tmp_path) -> None:
    """101-deal cluster == exactly one provider page: page 3 cannot
    distinguish 'cluster ended' from 'cluster continues' — the guard
    fires either way (fail-closed honesty, pinned)."""
    rows = [deal(i, 1000) for i in range(1, 102)]
    stub = FaithfulProviderStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    p1 = d("deals-history", _req(from_ms=0, to_ms=10_000, limit=100))
    assert p1["has_more"] is True
    p2 = d("deals-history", _req(from_ms=1000, cursor_deal_id=100,
                                 to_ms=10_000, limit=100))
    assert [x["deal_id"] for x in p2["deals"]] == [101]
    assert p2["has_more"] is True
    with pytest.raises(RuntimeError, match="UNPROVABLE"):
        d("deals-history", _req(from_ms=1000, cursor_deal_id=101,
                                 to_ms=10_000, limit=100))


def test_dispatcher_small_cluster_never_hits_guard(tmp_path) -> None:
    """Cluster well inside one provider page: one honest page, no guard,
    clean termination."""
    rows = [deal(i, 1000) for i in range(1, 6)]
    stub = FaithfulProviderStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    payload = owner.build_dispatcher()(
        "deals-history", _req(from_ms=0, to_ms=10_000, limit=100)
    )
    assert payload["count"] == 5
    assert payload["has_more"] is False
    assert payload["next_from_ms"] is None and payload["next_deal_id"] is None


def test_dispatcher_mixed_ms_window_converges_with_empty_tail(tmp_path) -> None:
    """Same-ms PAIR followed by later rows (limit=2): pages advance
    across milliseconds, and the window ends with an honest EMPTY tail
    page (non-full prefix, everything consumed by the keyset drop →
    has_more=false is sound) — no guard, complete pull."""
    rows = [
        deal(1, 1000), deal(2, 1000),  # same-ms pair at the head
        deal(3, 2000),                  # later row
    ]
    stub = FaithfulProviderStub(rows)
    owner = make_owner(tmp_path, FakeSession(), deals_fn=stub)
    owner.start()
    drive(owner, 0.4)
    d = owner.build_dispatcher()
    p1 = d("deals-history", _req(from_ms=0, to_ms=10_000, limit=2))
    assert [x["deal_id"] for x in p1["deals"]] == [1, 2]
    assert p1["has_more"] is True  # FULL prefix — never claims completeness
    assert (p1["next_from_ms"], p1["next_deal_id"]) == (1000, 2)
    p2 = d("deals-history", _req(from_ms=1000, cursor_deal_id=2,
                                 to_ms=10_000, limit=2))
    assert [x["deal_id"] for x in p2["deals"]] == [3]
    assert p2["has_more"] is True  # prefix was full again (3 of 3)
    assert (p2["next_from_ms"], p2["next_deal_id"]) == (2000, 3)
    p3 = d("deals-history", _req(from_ms=2000, cursor_deal_id=3,
                                 to_ms=10_000, limit=2))
    # Prefix from 2000 = [d3] only — NOT full → tail fully enumerated;
    # d3 itself is re-served and keyset-dropped → empty honest terminal.
    assert p3["deals"] == []
    assert p3["has_more"] is False
    assert p3["next_from_ms"] is None and p3["next_deal_id"] is None


# ── F1 (Rin r1): seam-level test against the REAL SDK descriptor ──────


def test_session_deals_fn_maps_real_proto_deal_with_close_detail() -> None:
    """Descriptor-TRUE seam test (F1 regression pin): build a real
    ProtoOADealListRes (proto2, required fields populated), wrap it in a
    transport envelope (payloadType + payload bytes — what session.send
    actually returns), and assert session_deals_fn maps the deal incl.
    closePositionDetail. The delivered code used the snake_case name
    close_position_detail, which raises ValueError on the FIRST deal row
    of the first live call — this test exercises the descriptor-true
    camelCase name so the class cannot regress."""
    from types import SimpleNamespace

    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOADealListRes
    from ctrader_open_api.messages.OpenApiModelMessages_pb2 import (
        ProtoOADealStatus,
        ProtoOATradeSide,
    )
    from ctrader_open_api.protobuf import Protobuf

    from ctrader_broker.service import session_deals_fn

    res = ProtoOADealListRes()
    res.ctidTraderAccountId = ACCT_SLOT_A
    res.hasMore = False
    d = res.deal.add()
    d.dealId = 7
    d.orderId = 70
    d.positionId = 11
    d.volume = 1_700_000
    d.filledVolume = 1_700_000
    d.symbolId = 2864
    d.createTimestamp = 1000
    d.executionTimestamp = 1050
    d.utcLastUpdateTimestamp = 1050
    d.executionPrice = 3551.5
    d.tradeSide = ProtoOATradeSide.BUY
    d.dealStatus = ProtoOADealStatus.FILLED
    d.commission = -35
    d.moneyDigits = 2
    # Descriptor-TRUE camelCase name (F1): closePositionDetail.
    cpd = d.closePositionDetail
    cpd.entryPrice = 3550.0
    cpd.grossProfit = -1234
    cpd.swap = -10
    cpd.commission = -35
    cpd.balance = 98_765
    cpd.quoteToDepositConversionRate = 1.0
    cpd.closedVolume = 1_700_000
    cpd.balanceVersion = 1
    cpd.pnlConversionFee = 0
    cpd.moneyDigits = 2

    envelope = SimpleNamespace(
        payloadType=res.payloadType, payload=res.SerializeToString()
    )
    sent: dict = {}

    class SeamSession:
        def _get_order_api(self):
            return SimpleNamespace(_account_id=ACCT_SLOT_A)

        def send(self, req, label, timeout=None):
            sent["req"] = req
            return envelope

    rows = session_deals_fn(SeamSession(), 0, 9999, max_rows=5)
    req = sent["req"]
    assert req.ctidTraderAccountId == ACCT_SLOT_A
    assert req.fromTimestamp == 0 and req.toTimestamp == 9999
    assert req.maxRows == 5
    assert len(rows) == 1
    r = rows[0]
    assert r["deal_id"] == 7 and r["position_id"] == 11
    assert r["trade_side"] == "BUY" and r["deal_status"] == "FILLED"
    assert r["volume"] == 1_700_000 and r["money_digits"] == 2
    # F1: the close detail SURVIVES the descriptor-true field name.
    cp = r["close_position_detail"]
    assert cp is not None, (
        "close detail lost — field-name regression (card 21f19906 F1)"
    )
    assert cp["entry_price"] == 3550.0
    assert cp["gross_profit"] == -1234
    assert cp["balance"] == 98_765
    assert cp["money_digits"] == 2
    # Protobuf.extract round-trip proof: the envelope really parses.
    parsed = Protobuf.extract(envelope)
    assert parsed.deal[0].closePositionDetail.entryPrice == 3550.0
