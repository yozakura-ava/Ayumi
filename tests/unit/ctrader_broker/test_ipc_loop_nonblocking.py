"""Regression coverage for selector-loop starvation by upstream reads."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from ctrader_broker.client import BrokerClient
from ctrader_broker.ipc import BrokerIPCServer
from ctrader_broker.session_owner import BrokerSessionOwner, _Timer


def test_slow_positions_does_not_starve_subscribe_or_ping() -> None:
    entered = threading.Event()
    release = threading.Event()

    def dispatch(method: str, params: dict, client_id: int = 0) -> dict:
        if method == "positions":
            entered.set()
            assert release.wait(6.0), "test did not release the slow positions call"
            return {"positions": [], "request": params.get("marker")}
        if method == "subscribe-feed":
            return {"subscribed": True, "client_id": client_id}
        if method == "ping":
            return {"pong": True}
        raise AssertionError(f"unexpected method {method}")

    # AF_UNIX paths are capped at 108 bytes; pytest's nested tmp_path can
    # exceed that cap in this workspace, so keep this regression socket short.
    socket_path = Path(tempfile.gettempdir()) / f"ayumi-ipc-{os.getpid()}.sock"
    socket_path.unlink(missing_ok=True)
    server = BrokerIPCServer(socket_path, dispatch)
    server.start()
    stop = threading.Event()

    def pump() -> None:
        while not stop.is_set():
            server.poll(0.01)

    loop = threading.Thread(target=pump, daemon=True)
    loop.start()
    slow_result: dict = {}
    slow_error: list[BaseException] = []

    def slow_request() -> None:
        try:
            slow_result.update(
                BrokerClient(socket_path, timeout_s=6.0).request(
                    "positions", {"marker": "slow"}
                )
            )
        except BaseException as exc:  # pragma: no cover - failure reporting
            slow_error.append(exc)

    slow = threading.Thread(target=slow_request)
    slow.start()
    try:
        assert entered.wait(1.0), "positions did not reach the worker"
        deadline = time.monotonic() + 1.0
        assert BrokerClient(socket_path, timeout_s=1.0).request(
            "subscribe-feed", {"channels": ["positions"]}
        )["subscribed"]
        assert time.monotonic() < deadline, "subscribe-feed exceeded 1 second"
        ping_started = time.monotonic()
        assert BrokerClient(socket_path, timeout_s=1.0).ping()["pong"]
        assert time.monotonic() - ping_started < 1.0, "ping exceeded 1 second"
    finally:
        release.set()
        slow.join(timeout=3.0)
        stop.set()
        loop.join(timeout=2.0)
        server.close()
        socket_path.unlink(missing_ok=True)

    assert not slow_error
    assert slow_result == {"positions": [], "request": "slow"}

from contextlib import contextmanager

from ctrader_broker.errors import BrokerProtocolError, BrokerUnavailableError


@contextmanager
def _running_server(dispatch):
    path = Path(tempfile.gettempdir()) / f"ayumi-ipc-{os.getpid()}-{threading.get_ident()}.sock"
    path.unlink(missing_ok=True)
    server = BrokerIPCServer(path, dispatch)
    server.start()
    stop = threading.Event()

    def pump() -> None:
        while not stop.is_set():
            server.poll(0.005)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    try:
        yield server, path
    finally:
        stop.set()
        thread.join(timeout=2.0)
        server.close()
        path.unlink(missing_ok=True)


def _request(path, method, params=None, timeout=2.0):
    return BrokerClient(path, timeout_s=timeout).request(method, params or {})


def test_lifecycle_transition_waits_for_inflight_call_and_blocks_old_session() -> None:
    entered = threading.Event()
    release = threading.Event()
    calls = []
    transition_started = threading.Event()

    def dispatch(method, params, client_id=0):
        calls.append((method, "old" if not transition_started.is_set() else "transition"))
        if method == "positions":
            entered.set()
            assert release.wait(2.0)
        return {"ok": True}

    transition_done = threading.Event()
    with _running_server(dispatch) as (server, path):
        worker = threading.Thread(target=lambda: _request(path, "positions"))
        worker.start()
        assert entered.wait(1.0)
        transitioned = threading.Event()

        def transition():
            with server.lifecycle_transition():
                transition_started.set()
                transition_done.set()
                assert not calls[1:]
            transitioned.set()

        lifecycle = threading.Thread(target=transition)
        lifecycle.start()
        assert not transitioned.wait(0.1), "transition completed while pooled call was in flight"
        release.set()
        assert transitioned.wait(1.0)
        worker.join(1.0)
        assert all(label == "old" for method, label in calls if method == "positions")
        assert len([method for method, _ in calls if method == "positions"]) == 1


def test_close_waits_for_inflight_worker_before_teardown() -> None:
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def dispatch(method, params, client_id=0):
        if method == "positions":
            entered.set()
            assert release.wait(2.0)
            returned.set()
        return {"ok": True}

    with _running_server(dispatch) as (server, path):
        request_error = []

        def request_once():
            try:
                _request(path, "positions")
            except BaseException as exc:
                request_error.append(exc)

        request = threading.Thread(target=request_once)
        request.start()
        assert entered.wait(1.0)
        closing = threading.Thread(target=server.close)
        closing.start()
        time.sleep(0.1)
        assert closing.is_alive(), "close tore down while worker was in use"
        assert not returned.is_set()
        release.set()
        closing.join(1.0)
        request.join(1.0)
        assert returned.is_set()
        assert not closing.is_alive()
        assert request_error and isinstance(request_error[0], BrokerProtocolError)


def test_request_during_teardown_returns_unavailable_without_invoking_handler() -> None:
    entered = threading.Event()
    release = threading.Event()
    invoked = 0
    lock = threading.Lock()

    def dispatch(method, params, client_id=0):
        nonlocal invoked
        with lock:
            invoked += 1
        if method == "positions":
            entered.set()
            assert release.wait(2.0)
        return {"ok": True}

    with _running_server(dispatch) as (server, path):
        first = threading.Thread(target=lambda: _request(path, "positions"))
        first.start()
        assert entered.wait(1.0)
        transition_done = threading.Event()
        transition_ready = threading.Event()

        def teardown():
            with server.lifecycle_transition():
                transition_ready.set()
                transition_done.set()

        transition = threading.Thread(target=teardown)
        transition.start()
        release.set()
        assert transition_done.wait(1.0)
        transition.join(1.0)
        first.join(1.0)
        with server.lifecycle_transition():
            error: list[BrokerProtocolError | BrokerUnavailableError] = []
            request = threading.Thread(
                target=lambda: _capture_error(error, path, "positions")
            )
            request.start()
            request.join(1.0)
            assert error and error[0].error_code == "E_UNAVAILABLE"
            assert invoked == 1


def _capture_error(out, path, method):
    try:
        _request(path, method, timeout=1.0)
    except (BrokerUnavailableError, BrokerProtocolError) as exc:
        if getattr(exc, "error_code", None) == "E_UNAVAILABLE" or isinstance(exc, BrokerUnavailableError):
            out.append(exc)


def test_protective_lane_not_blocked_by_five_query_calls() -> None:
    entered = threading.Event()
    release = threading.Event()
    active = 0
    lock = threading.Lock()

    def dispatch(method, params, client_id=0):
        nonlocal active
        if method == "positions":
            with lock:
                active += 1
                if active >= 1:
                    entered.set()
            assert release.wait(5.5)
        return {"method": method}

    with _running_server(dispatch) as (_server, path):
        queries = [threading.Thread(target=lambda: _request(path, "positions", timeout=6.0)) for _ in range(5)]
        for query in queries:
            query.start()
        assert entered.wait(1.0)
        time.sleep(0.1)  # let the other four requests fill the query lane queue
        started = time.monotonic()
        assert _request(path, "amend-position", {"position_id": 1}, timeout=1.0)["method"] == "amend-position"
        assert time.monotonic() - started < 1.0
        release.set()
        for query in queries:
            query.join(2.0)


def test_query_lane_bound_rejects_without_running_handler() -> None:
    entered = threading.Event()
    release = threading.Event()
    started = 0
    lock = threading.Lock()

    def dispatch(method, params, client_id=0):
        nonlocal started
        if method == "positions":
            with lock:
                started += 1
                if started == 1:
                    entered.set()
            assert release.wait(5.5)
        return {"ok": True}

    with _running_server(dispatch) as (_server, path):
        workers = [threading.Thread(target=lambda: _request(path, "positions", timeout=6.0)) for _ in range(8)]
        for worker in workers:
            worker.start()
        assert entered.wait(1.0)
        deadline = time.monotonic() + 1.0
        while _server.stats()["requests_served"] < 8 and time.monotonic() < deadline:
            time.sleep(0.01)
        before = started
        started_at = time.monotonic()
        error: list[BrokerProtocolError | BrokerUnavailableError] = []
        _capture_error(error, path, "positions")
        assert error and error[0].error_code == "E_UNAVAILABLE"
        assert time.monotonic() - started_at < 1.0
        assert started == before
        release.set()
        for worker in workers:
            worker.join(2.0)


def test_concurrent_pooled_requests_have_exact_thread_safe_counters() -> None:
    def dispatch(method, params, client_id=0):
        if method == "positions":
            return {"ok": True}
        raise BrokerUnavailableError("synthetic pooled error")

    count = 8
    errors: list[BaseException] = []
    with _running_server(dispatch) as (server, path):
        def request(method):
            try:
                _request(path, method)
            except BaseException as exc:
                errors.append(exc)
        threads = [threading.Thread(target=request, args=("positions",)) for _ in range(count)]
        threads += [threading.Thread(target=request, args=("account",)) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3.0)
        deadline = time.monotonic() + 1.0
        while server.stats()["requests_served"] < 2 * count and time.monotonic() < deadline:
            time.sleep(0.01)
        stats = server.stats()
        assert stats["requests_served"] == 2 * count
        assert stats["errors_served"] == count
        assert len(errors) == count
        assert server._completed.maxsize == 14


def test_lifecycle_timer_never_waits_on_gate_and_defers_mutation() -> None:
    """The real owner timer path uses a try-only transition (no supervisor wait)."""
    from ctrader_broker.ipc import _SessionGate
    gate = _SessionGate()
    mutated: list[str] = []
    assert gate.try_enter()
    owner = object.__new__(BrokerSessionOwner)
    owner._halted = False
    owner._clock = time.monotonic
    owner._timers = [_Timer("connect", 0, lambda: mutated.append("connected"), interval_s=1)]
    owner.lifecycle_gate_cb = lambda **kw: gate.try_transition()
    started = time.monotonic()
    owner.fire_due()
    assert time.monotonic() - started < 0.05
    assert not mutated
    gate.leave()
    owner._timers[0].next_due = 0
    owner.fire_due()
    assert mutated == ["connected"]


def test_positions_push_fire_due_refused_gate_publishes_nothing_then_catches_up() -> None:
    """A held lifecycle transition cannot become a false disconnected event."""
    server = BrokerIPCServer(Path(tempfile.gettempdir()) / f"ayumi-push-{os.getpid()}.sock", lambda *args: {})
    published: list[dict | None] = []
    threads: list[str] = []
    owner = object.__new__(BrokerSessionOwner)
    owner._halted = False
    owner._clock = time.monotonic
    owner._account_id = 7
    owner._hub = SimpleNamespace(subscriber_count=lambda *a, **k: 1,
                                 fanout=lambda *a, **k: published.append(a[1]))
    owner._event_queue = __import__("queue").Queue()
    owner._timers = [_Timer("positions-push", 0, owner._positions_push_job, interval_s=0.01)]
    owner.positions_push_dispatch_cb = server.schedule_positions_push
    def snap():
        threads.append(threading.current_thread().name)
        return {"positions": [{"symbol": "EURUSD"}]}
    owner.positions_snapshot = snap
    owner._publish_positions_push = lambda value: published.append(value)
    owner.lifecycle_gate_cb = server.lifecycle_transition
    held = server.lifecycle_transition()
    held.__enter__()
    assert held is not None
    try:
        owner.fire_due()
        time.sleep(0.05)
        owner.drain_events()
        assert published == []
    finally:
        held.__exit__(None, None, None)
    owner._timers[0].next_due = 0
    owner.fire_due()
    deadline = time.monotonic() + 1
    while not published and time.monotonic() < deadline:
        owner.drain_events()
        time.sleep(0.01)
    assert published and isinstance(published[-1], dict)
    assert published[-1]["positions"]
    assert threads and threads[0].startswith("broker-ipc-query")
    server.close()


def test_concurrent_amend_send_query_creates_one_api_and_keeps_verdicts() -> None:
    import ctrader_broker.session_owner as session_owner_module

    created = []
    class FakeApi:
        def __init__(self, session, account):
            self._session = session
            created.append(self)
            time.sleep(0.05)
        def amend_position_sltp(self, *args, **kwargs):
            return {"verdict": "amend"}
    old = session_owner_module.SessionOrderApi
    session_owner_module.SessionOrderApi = FakeApi
    try:
        owner = object.__new__(session_owner_module.BrokerSessionOwner)
        owner._session = object()
        owner._account_id = 7
        owner._default_order_api = None
        owner._amend_fn = None
        owner._order_api_lock = threading.Lock()
        results = []
        threads = [threading.Thread(target=lambda: results.append(owner._resolve_amend_fn())) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(1.0)
        assert len(created) == 1
        assert results and all(result.__func__ is created[0].amend_position_sltp.__func__ for result in results)
    finally:
        session_owner_module.SessionOrderApi = old


def test_same_position_amend_rejects_second_without_upstream_send() -> None:
    import ctrader_broker.session_owner as session_owner_module

    owner = object.__new__(session_owner_module.BrokerSessionOwner)
    owner._session = type("Session", (), {"is_operational": True})()
    owner._amend_fn = None
    owner._account_id = 1
    owner._default_order_api = None
    owner._order_api_lock = threading.Lock()
    owner._amend_inflight = set()
    owner._amend_inflight_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    calls = []
    def amend(pid, **kwargs):
        calls.append(pid)
        entered.set()
        assert release.wait(1.0)
        return {"status": "ok"}
    owner._resolve_amend_fn = lambda: amend
    params = {"position_id": 7, "sl": 1.1, "ref_price": 1.0}
    first = threading.Thread(target=lambda: owner.amend_position(params))
    first.start()
    assert entered.wait(1.0)
    try:
        owner.amend_position(params)
    except BrokerUnavailableError as exc:
        assert exc.code == "E_UNAVAILABLE"
    else:
        raise AssertionError("same-position amend was not rejected")
    assert calls == [7]
    release.set()
    first.join(1.0)
    owner.amend_position({**params, "position_id": 8})
    assert calls == [7, 8]


def test_completed_queue_is_total_lane_capacity_and_drains_on_close() -> None:
    server = BrokerIPCServer(Path(tempfile.gettempdir()) / f"ayumi-bound-{os.getpid()}.sock", lambda *args: {})
    assert server._completed.maxsize == (4 + 4 + 4 + 2)
    assert server._completed.maxsize == 14
    client = type("Client", (), {"cid": 1})()
    server._completed.put_nowait((client, b"", "queued"))
    assert server._completed.qsize() == 1
    server._flush_completed()
    assert server._completed.empty()
    server._query_workers.shutdown(wait=True)
    server._protective_workers.shutdown(wait=True)


def test_amend_send_order_and_query_keep_request_correlations() -> None:
    replies = {}
    lock = threading.Lock()
    def dispatch(method, params, client_id=0):
        result = {"method": method, "request": params["request"]}
        with lock:
            replies[params["request"]] = result
        return result
    with _running_server(dispatch) as (_server, path):
        calls = [("amend-position", "amend"), ("send-order", "order"), ("positions", "query")]
        threads = [threading.Thread(target=lambda m=m, r=r: _request(path, m, {"request": r})) for m, r in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
    assert replies == {r: {"method": m, "request": r} for m, r in calls}
