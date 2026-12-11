"""Regression coverage for selector-loop starvation by upstream reads."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path

from ctrader_broker.client import BrokerClient
from ctrader_broker.ipc import BrokerIPCServer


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
