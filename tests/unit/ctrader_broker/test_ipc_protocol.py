"""CB1 IPC protocol tests — real unix sockets, transport-level behaviour.

The IPC server is deliberately single-threaded (explicit event loop): tests
pump ``poll()`` from one helper thread while clients connect in the main
thread — mirroring the production supervisor arrangement.
"""

from __future__ import annotations

import socket
import threading
from contextlib import contextmanager

import pytest
from ctrader_broker import protocol
from ctrader_broker.errors import BrokerNotConnectedError, BrokerProtocolError
from ctrader_broker.ipc import BrokerIPCServer
from ctrader_broker.client import BrokerClient


# ── Helpers ────────────────────────────────────────────────────────────────


@contextmanager
def pump(server: BrokerIPCServer, interval: float = 0.01):
    """Drive the single-threaded event loop from one helper thread."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            server.poll(interval)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2.0)


def ok_dispatcher(method: str, params: dict, client_id: int = 0) -> dict:
    return {"echo": method, "params": params}


@pytest.fixture
def server(tmp_path):
    srv = BrokerIPCServer(tmp_path / "test.sock", ok_dispatcher)
    srv.start()
    yield srv
    srv.close()


# ── Protocol encoding/decoding ─────────────────────────────────────────────


def test_encode_request_frame_shape() -> None:
    raw = protocol.encode_request("status", None, req_id="r7")
    assert raw.endswith(b"\n")
    obj = __import__("json").loads(raw.decode())
    assert obj == {"v": 1, "id": "r7", "method": "status"}


def test_parse_request_rejects_unknown_method() -> None:
    with pytest.raises(protocol.ProtocolViolation) as excinfo:
        protocol.parse_request(protocol.encode_request("bogus-method"))
    assert excinfo.value.code == protocol.E_UNKNOWN_METHOD


def test_parse_request_rejects_bad_version_and_shape() -> None:
    with pytest.raises(protocol.ProtocolViolation) as v_err:
        protocol.parse_request(b'{"v": 99, "method": "ping"}\n')
    assert v_err.value.code == protocol.E_BAD_REQUEST
    with pytest.raises(protocol.ProtocolViolation):
        protocol.parse_request(b'{"v": 1, "method": 42}\n')


def test_parse_response_error_envelope_raises_protocol_error() -> None:
    raw = protocol.encode_response_error("E_NOT_CONNECTED", "down", req_id="x")
    with pytest.raises(BrokerProtocolError) as excinfo:
        protocol.parse_response(raw)
    assert excinfo.value.error_code == "E_NOT_CONNECTED"


# ── Live socket round-trips ────────────────────────────────────────────────


def test_ping_roundtrip(server, tmp_path) -> None:
    with pump(server):
        client = BrokerClient(tmp_path / "test.sock")
        result = client.request("ping", {"x": 1})
        assert result["echo"] == "ping"
        assert result["params"] == {"x": 1}
        assert server.stats()["requests_served"] >= 1


def test_error_envelope_for_unknown_method_over_socket(server, tmp_path) -> None:
    with pump(server):
        client = BrokerClient(tmp_path / "test.sock")
        with pytest.raises(BrokerProtocolError) as excinfo:
            client.request("bogus-method")
        assert excinfo.value.error_code == protocol.E_UNKNOWN_METHOD
        assert server.stats()["errors_served"] == 1


def test_malformed_json_gets_bad_request_envelope(server, tmp_path) -> None:
    with pump(server):
        raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_sock.settimeout(2.0)
        raw_sock.connect(str(tmp_path / "test.sock"))
        raw_sock.sendall(b"this is not json\n")
        buf = bytearray()
        while b"\n" not in buf:
            chunk = raw_sock.recv(4096)
            assert chunk, "connection closed without reply"
            buf.extend(chunk)
        raw_sock.close()
        reply = __import__("json").loads(bytes(buf[: buf.index(b"\n")]).decode())
        assert reply["ok"] is False
        assert reply["error"]["code"] == protocol.E_BAD_REQUEST


def test_oversize_frame_rejected_and_connection_closed(server, tmp_path) -> None:
    with pump(server):
        raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_sock.settimeout(2.0)
        raw_sock.connect(str(tmp_path / "test.sock"))
        raw_sock.sendall(b"x" * (protocol.MAX_MESSAGE_BYTES + 10) + b"\n")
        buf = bytearray()
        try:
            while b"\n" not in buf:
                chunk = raw_sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
        except (TimeoutError, ConnectionError, OSError):
            pass
        raw_sock.close()
        assert b"E_BAD_REQUEST" in bytes(buf) or b"exceeds size cap" in bytes(buf)


def test_two_clients_interleaved_on_single_loop(server, tmp_path) -> None:
    """Two concurrent clients are both served by the ONE event-loop thread."""
    with pump(server):
        c1 = BrokerClient(tmp_path / "test.sock")
        c2 = BrokerClient(tmp_path / "test.sock")
        assert c1.request("ping", {"who": 1})["params"] == {"who": 1}
        assert c2.request("ping", {"who": 2})["params"] == {"who": 2}
        assert c1.request("ping", {"who": 3})["params"] == {"who": 3}
        # CI order/timing (card 36c4ef2d): BrokerClient uses a SHORT-LIVED
        # socket per request, so the server drops each client (EOF -> _drop)
        # as soon as the pump loop notices the closed fd. Whether that
        # happens before stats() is a race — CI regularly loses it, so
        # clients_connected is not a stable assertion. The interleaved-
        # service property under test is exactly that all three requests
        # from two logical clients were served by the ONE loop thread.
        assert server.stats()["requests_served"] >= 3


def test_dispatcher_broker_error_maps_to_envelope(tmp_path) -> None:
    def failing_dispatcher(method: str, params: dict, client_id: int = 0) -> dict:
        raise BrokerNotConnectedError("session not operational — no positions served")

    srv = BrokerIPCServer(tmp_path / "fail.sock", failing_dispatcher)
    srv.start()
    try:
        with pump(srv):
            client = BrokerClient(tmp_path / "fail.sock")
            with pytest.raises(BrokerProtocolError) as excinfo:
                client.positions()
            assert excinfo.value.error_code == protocol.E_NOT_CONNECTED
    finally:
        srv.close()


def test_dispatcher_crash_maps_to_internal_error(tmp_path) -> None:
    def crashing_dispatcher(method: str, params: dict, client_id: int = 0) -> dict:
        raise ValueError("boom")

    srv = BrokerIPCServer(tmp_path / "crash.sock", crashing_dispatcher)
    srv.start()
    try:
        with pump(srv):
            client = BrokerClient(tmp_path / "crash.sock")
            with pytest.raises(BrokerProtocolError) as excinfo:
                client.status()
            assert excinfo.value.error_code == protocol.E_INTERNAL
    finally:
        srv.close()


def test_start_refuses_live_socket(tmp_path) -> None:
    srv1 = BrokerIPCServer(tmp_path / "live.sock", ok_dispatcher)
    srv1.start()
    try:
        with pytest.raises(Exception, match="live broker already answers"):
            BrokerIPCServer(tmp_path / "live.sock", ok_dispatcher).start()
    finally:
        srv1.close()
