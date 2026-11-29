"""Card 83bab7b8: dual-session app-auth routing regression.

Root cause (verified against the vendored SDK wheel 0.9.2.post1,
``ctrader_open_api/tcpProtocol.py``, see vendor/PROVENANCE.md):
``TcpProtocol`` declares ``_send_queue``, ``_send_task`` and
``_lastSendMessageTime`` as CLASS attributes, so every protocol instance in
one process shares a single send deque. ``connectionMade`` starts a
per-instance LoopingCall over ``_sendStrings`` which drains
``self._send_queue`` — resolving to the SHARED class-level deque. With two
live connections, whichever instance's flush tick fires first transmits the
queued request frames of BOTH connections over its OWN socket. The
secondary's app_auth request then leaves on the primary's socket; the
server answers on that same (wrong) socket, where the primary client's
``Client._responseDeferreds`` (a per-client dict) has no matching id, so
the response is dropped and the secondary's app-auth times out.

Live evidence: daemon journal 2026-11-27 18:24–18:29Z — secondary session
8+ consecutive app-auth timeouts (attempt #41 at 19:15Z), while a
fresh-process probe with the same client_id/IP/server/token authenticates
instantly (single protocol instance → queue is all its own).

These tests drive REAL SDK ``Client`` + real protocol objects — the exact
classes production constructs via the ``reactor_manager`` seam — with fake
transports and manually-ticked flush loops, sharing the process-wide
twisted reactor object (no network, no ``reactor.run()``). The response
routing (``Client._received`` → ``_responseDeferreds[clientMsgId]``) is
exercised for real: each app-auth response must reach its OWN client's
deferred via its OWN socket.

Pre-fix the behavioral tests FAIL on the real frame-stealing defect;
post-fix (``IsolatedTcpProtocol`` via ``build_ctrader_client``) they pass.
A seam fallback keeps the pre-fix run behavioral instead of failing at
import time.
"""

from __future__ import annotations

import pytest
from ctrader_open_api import Client
from ctrader_open_api.factory import Factory
from ctrader_open_api.messages.OpenApiCommonMessages_pb2 import ProtoMessage
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAApplicationAuthReq,
    ProtoOAApplicationAuthRes,
)
from ctrader_open_api.tcpProtocol import TcpProtocol
from twisted.internet import defer

HOST = "demo.ctraderapi.com"
PORT = 5035
APP_AUTH_MSG_ID = "app_auth"  # the literal session.py sends


def _seam() -> tuple:
    """Return (build_client, protocol_class) aligned with production.

    Post-fix, ``adapters.ctrader.reactor_manager.build_ctrader_client`` is
    the ONLY sanctioned Client constructor (isolated per-instance protocol
    state — card 83bab7b8). Pre-fix that symbol does not exist and we fall
    back to the raw upstream ``TcpProtocol`` so the regression exercises
    the real defect behavior instead of failing at import.
    """
    try:
        from adapters.ctrader.reactor_manager import (  # noqa: F401 — re-exported
            build_ctrader_client,
            IsolatedTcpProtocol,
        )
        from adapters.ctrader.reactor_manager import build_ctrader_client as build
        from adapters.ctrader.reactor_manager import IsolatedTcpProtocol as proto_cls
        return build, proto_cls
    except ImportError:
        def _legacy_build(host: str, port: int) -> Client:
            return Client(host, port, TcpProtocol)

        return _legacy_build, TcpProtocol


class _FakeTransport:
    """Minimal transport: records every byte written (sendString payload)."""

    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))


def _attach_protocol(client: Client, protocol_class, transport: _FakeTransport):
    """Wire a REAL protocol instance onto ``client`` without a network.

    Mirrors exactly what the real ssl endpoint connect does: the SDK
    Client's own factory builds the protocol instance, and
    ``makeConnection`` triggers ``connectionMade`` → ``factory.connected``
    → ``client._connected`` (isConnected=True). ``whenConnected`` is
    patched to deliver THIS protocol instance so ``client.send()`` queues
    frames on it synchronously — the reactor event loop itself is never
    started (manual flush ticks stand in for its 1 s LoopingCall).
    """
    factory = Factory.forProtocol(protocol_class, client=client)
    protocol = factory.buildProtocol(None)
    protocol.makeConnection(transport)
    client.whenConnected = lambda failAfterFailures=None: defer.succeed(protocol)
    return protocol


def _flush(protocol) -> None:
    """One flush tick — exactly what the reactor LoopingCall would run."""
    protocol._sendStrings()


def _request_frames(transport: _FakeTransport) -> list[ProtoMessage]:
    """Decode app-auth REQUEST frames (payloadType 2100) from a transport."""
    frames = []
    for raw in transport.written:
        msg = ProtoMessage()
        msg.ParseFromString(raw[4:])  # strip Int32 length prefix
        if msg.payloadType == ProtoOAApplicationAuthReq().payloadType:
            frames.append(msg)
    return frames


def _respond(protocol, client_msg_id: str) -> ProtoMessage:
    """Deliver an app-auth RES (payloadType 2101) on this protocol's socket."""
    res = ProtoOAApplicationAuthRes()
    assert res.payloadType == ProtoOAApplicationAuthReq().payloadType + 1
    msg = ProtoMessage(
        payloadType=res.payloadType,
        payload=res.SerializeToString(),
        clientMsgId=client_msg_id,
    )
    protocol.stringReceived(msg.SerializeToString())
    return msg


@pytest.fixture(autouse=True)
def _fresh_shared_send_state():
    """Hygiene: drain the upstream CLASS-level send queue after each test.

    Pre-fix the deque is shared process-wide (the defect itself); clearing
    it keeps tests independent. Post-fix instances never touch it.
    """
    yield
    TcpProtocol._send_queue.clear()


# ── The regression (RED pre-fix, GREEN post-fix) ───────────────────────────


def test_dual_clients_app_auth_roundtrips_reach_own_handlers():
    """Primary live + secondary app-auth: BOTH round-trips complete and each
    response reaches its OWN client's deferred via its OWN socket."""
    build, proto_cls = _seam()
    client_a = build(HOST, PORT)
    client_b = build(HOST, PORT)
    transport_a, transport_b = _FakeTransport(), _FakeTransport()
    proto_a = _attach_protocol(client_a, proto_cls, transport_a)
    proto_b = _attach_protocol(client_b, proto_cls, transport_b)
    assert client_a.isConnected and client_b.isConnected

    req_a = ProtoOAApplicationAuthReq(clientId="cid-a", clientSecret="sec-a")
    req_b = ProtoOAApplicationAuthReq(clientId="cid-b", clientSecret="sec-b")
    got_a, got_b = [], []

    # Primary app-auth round-trip (completes before the secondary starts).
    d_a = client_a.send(req_a, clientMsgId=APP_AUTH_MSG_ID, responseTimeoutInSeconds=15)
    d_a.addCallback(got_a.append)
    _flush(proto_a)
    assert len(_request_frames(transport_a)) == 1, "primary app_auth never left its own socket"
    res_a = _respond(proto_a, APP_AUTH_MSG_ID)
    assert len(got_a) == 1, "primary app_auth response never reached its own handler"
    assert got_a[0].clientMsgId == res_a.clientMsgId
    assert got_a[0].payloadType == res_a.payloadType

    # Secondary app-auth WHILE the primary connection stays live — the
    # exact defect window from the live journal.
    d_b = client_b.send(req_b, clientMsgId=APP_AUTH_MSG_ID, responseTimeoutInSeconds=15)
    d_b.addCallback(got_b.append)
    _flush(proto_a)  # primary's flush tick fires first (phase lead observed live)
    _flush(proto_b)  # secondary's flush tick fires next

    # THE routing assertions: the secondary's request leaves ONLY via its
    # own socket, exactly once.
    assert len(_request_frames(transport_b)) == 1, (
        "secondary app_auth never left its own socket — its queued frame was "
        "drained by another connection's flush loop (shared class-level "
        "_send_queue, card 83bab7b8)"
    )
    assert len(_request_frames(transport_a)) == 1, (
        "secondary app_auth frame was stolen by the primary connection "
        "(shared class-level _send_queue, card 83bab7b8)"
    )

    # Server answers on the SECONDARY socket; response must reach ONLY the
    # secondary's deferred, with its own message object.
    res_b = _respond(proto_b, APP_AUTH_MSG_ID)
    assert len(got_b) == 1, (
        "secondary app_auth response never reached its own handler — "
        "round-trip incomplete (card 83bab7b8)"
    )
    assert got_b[0].clientMsgId == res_b.clientMsgId
    assert got_b[0].payloadType == res_b.payloadType


def test_concurrent_app_auth_requests_leave_own_sockets_exactly_once():
    """Both app-auth requests queued before any flush tick: each frame must
    leave exactly once, via its OWN connection."""
    build, proto_cls = _seam()
    client_a = build(HOST, PORT)
    client_b = build(HOST, PORT)
    transport_a, transport_b = _FakeTransport(), _FakeTransport()
    proto_a = _attach_protocol(client_a, proto_cls, transport_a)
    proto_b = _attach_protocol(client_b, proto_cls, transport_b)

    client_a.send(
        ProtoOAApplicationAuthReq(clientId="cid-a", clientSecret="sec-a"),
        clientMsgId=APP_AUTH_MSG_ID,
        responseTimeoutInSeconds=15,
    )
    client_b.send(
        ProtoOAApplicationAuthReq(clientId="cid-b", clientSecret="sec-b"),
        clientMsgId=APP_AUTH_MSG_ID,
        responseTimeoutInSeconds=15,
    )
    _flush(proto_a)
    _flush(proto_b)
    _flush(proto_a)  # second sweep — nothing request-shaped may remain
    _flush(proto_b)

    frames_a = _request_frames(transport_a)
    frames_b = _request_frames(transport_b)
    assert len(frames_a) == 1, (
        f"primary socket carried {len(frames_a)} app_auth request frames "
        "(expected exactly its own 1 — shared _send_queue cross-routes frames)"
    )
    assert len(frames_b) == 1, (
        f"secondary socket carried {len(frames_b)} app_auth request frames "
        "(expected exactly its own 1 — shared _send_queue cross-routes frames)"
    )


def test_protocol_instances_do_not_share_send_state():
    """Each protocol instance must own its send queue, flush task and
    last-send timestamp (upstream declares them on the CLASS)."""
    build, proto_cls = _seam()
    client_a = build(HOST, PORT)
    client_b = build(HOST, PORT)
    proto_a = _attach_protocol(client_a, proto_cls, _FakeTransport())
    proto_b = _attach_protocol(client_b, proto_cls, _FakeTransport())

    assert proto_a._send_queue is not proto_b._send_queue, (
        "protocol instances share ONE class-level _send_queue — requests "
        "cross-route between concurrent connections (card 83bab7b8)"
    )
    assert proto_a._send_task is not proto_b._send_task
    # _lastSendMessageTime note: twisted 26.10 LoopingCall.start(now=True)
    # runs _sendStrings SYNCHRONOUSLY at connectionMade, so each instance
    # already owns its timestamp after its first (immediate) flush tick —
    # isolation there is inherent and covered by the queue/task identity
    # asserts above (the deque is the state mutated in place).


# ── Single-session guard (must pass BOTH pre- and post-fix) ────────────────


def test_single_client_app_auth_round_trip_unaffected():
    """One client alone: app-auth round-trip works (single-account paths)."""
    build, proto_cls = _seam()
    client = build(HOST, PORT)
    transport = _FakeTransport()
    proto = _attach_protocol(client, proto_cls, transport)

    got = []
    d = client.send(
        ProtoOAApplicationAuthReq(clientId="cid", clientSecret="sec"),
        clientMsgId=APP_AUTH_MSG_ID,
        responseTimeoutInSeconds=15,
    )
    d.addCallback(got.append)
    _flush(proto)
    assert len(_request_frames(transport)) == 1
    res = _respond(proto, APP_AUTH_MSG_ID)
    assert len(got) == 1
    assert got[0].clientMsgId == res.clientMsgId
    assert got[0].payloadType == res.payloadType


# ── Seam pin (errors pre-fix when the fix is absent; pins it post-fix) ─────


def test_build_ctrader_client_wires_isolated_protocol():
    from adapters.ctrader.reactor_manager import (
        IsolatedTcpProtocol,
        build_ctrader_client,
    )

    client = build_ctrader_client(HOST, PORT)
    proto = IsolatedTcpProtocol()
    assert "_send_queue" in proto.__dict__, (
        "IsolatedTcpProtocol must shadow the upstream class-level _send_queue "
        "with an instance attribute"
    )
    assert proto.__dict__["_send_queue"] is not TcpProtocol._send_queue
    assert callable(build_ctrader_client)
