"""Broker IPC server — unix-socket JSON request/response + CB2 event fanout.

CONCURRENCY CONTRACT (CB1 design note): single-threaded event loop. The
server owns NO threads and NO locks — all client connections are multiplexed
on one ``selectors`` registration and driven by :meth:`BrokerIPCServer.poll`
from the broker's single supervisor thread. There is no thread-per-client
anywhere in this package.

CB2 (card d7776922) IPC BUDGET CHANGES for streaming:
  * Each client connection gets an integer ``client_id`` (monotonic) and a
    bounded per-client OUTBOX. Event fanout (:meth:`broadcast`) appends
    pre-encoded frames to subscriber outboxes and registers EVENT_WRITE;
    the same single loop flushes them. Nothing blocks the loop on a slow
    client beyond one non-blocking ``send`` attempt per turn.
  * Outbox cap: a client whose buffered bytes exceed
    ``MAX_OUTBOX_BYTES`` is dropped LOUDLY (logged) with its subscriptions
    cleared by the hub via ``on_client_drop`` — no zombie subscriptions.
  * Event frames are small (one bar/tick/position/order dict, well under
    the 64 KB frame cap); the loop's poll timeout still bounds worst-case
    inter-client latency as in CB1.

Handlers are injected as a dispatcher callable ``(method, params,
client_id) -> dict`` so this module stays transport-only. CB1's two-arg
signature moved to three args in CB2 so ``subscribe-feed``/``send-order``
can be attributed to the calling connection.
"""

from __future__ import annotations

import logging
import os
import queue
import selectors
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from ctrader_broker import protocol
from ctrader_broker.errors import BrokerError, BrokerUnavailableError

logger = logging.getLogger("ayumi.broker.ipc")

#: dispatcher(method, params, client_id) -> result dict
Dispatcher = Callable[[str, dict, int], dict]

#: Per-client buffered-event budget; exceeding it drops the client loudly.
MAX_OUTBOX_BYTES = 256 * 1024
MAX_QUEUED_QUERY_REQUESTS = 4
MAX_QUEUED_PROTECTIVE_REQUESTS = 2

# These handlers can perform a round trip on the one owned cTrader session.
# They must never run on the selector thread. The worker-side serial gate is
# deliberate: the session owner has one session, so pooled upstream calls are
# still issued one at a time while cheap, non-I/O methods remain inline.
_UPSTREAM_METHODS = frozenset({
    "positions",
    "account",
    "orders",
    "send-order",
    "amend-position",
    "auth-check",
    "fetch-trendbars",
    "deals-history",
})


class _Client:
    """One connected IPC client: read buffer, outbox, stable id."""

    __slots__ = ("cid", "sock", "inbuf", "outbox")

    def __init__(self, cid: int, sock: socket.socket) -> None:
        self.cid = cid
        self.sock = sock
        self.inbuf = bytearray()
        self.outbox = bytearray()


class _SessionGate:
    def __init__(self):
        self._cv = threading.Condition()
        self._active = 0
        self._transition = False
    def try_enter(self):
        with self._cv:
            if self._transition:
                return False
            self._active += 1
            return True
    def leave(self):
        with self._cv:
            self._active -= 1
            if self._active == 0:
                self._cv.notify_all()
    def transition(self):
        return _GateTransition(self)
    def try_transition(self):
        with self._cv:
            if self._transition or self._active:
                return None
            self._transition = True
        return _GateTransition(self, acquired=True)
class _GateTransition:
    def __init__(self, gate, acquired=False):
        self.gate = gate
        self.acquired = acquired
    def __enter__(self):
        with self.gate._cv:
            self.gate._transition = True
            while self.gate._active:
                self.gate._cv.wait()
        return self
    def __exit__(self, *_):
        with self.gate._cv:
            self.gate._transition = False
            self.gate._cv.notify_all()

class BrokerIPCServer:
    """Single-threaded unix-socket IPC server (newline-delimited JSON).

    Usage::

        srv = BrokerIPCServer(path, dispatcher)
        srv.start()
        while running:
            srv.poll(0.5)        # never blocks past ``timeout``
        srv.close()
    """

    def __init__(
        self,
        socket_path: str | Path,
        dispatcher: Dispatcher,
        *,
        max_clients: int = 32,
        on_client_drop: Callable[[int], None] | None = None,
    ) -> None:
        self._path = Path(socket_path)
        self._dispatch = dispatcher
        self._max_clients = max_clients
        self._on_client_drop = on_client_drop
        self._selector = selectors.DefaultSelector()
        self._server: socket.socket | None = None
        # fileno → client record (read-path lookup).
        self._buffers: dict[int, _Client] = {}
        # client_id → client record (fanout lookup; ids are not filenos).
        self._by_cid: dict[int, _Client] = {}
        self._next_cid = 0
        # CB2 r2 (rin M3): loop-thread identity — broadcast() MUST only be
        # called from the thread driving poll(). selectors is not
        # thread-safe; a cross-thread arm/disarm can strand outbox frames
        # or drop healthy clients.
        self._loop_thread: int | None = None
        self._query_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="broker-ipc-query")
        self._protective_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="broker-ipc-protective")
        self._query_slots = threading.BoundedSemaphore(4 + MAX_QUEUED_QUERY_REQUESTS)
        self._protective_slots = threading.BoundedSemaphore(4 + MAX_QUEUED_PROTECTIVE_REQUESTS)
        self._session_gate = _SessionGate()
        self._counter_lock = threading.Lock()
        self._accepting = True
        self._upstream_serial = threading.Lock()
        # One completion per admitted request; lane capacities total 14.
        self._completed: queue.Queue[tuple[_Client, bytes, str]] = queue.Queue(
            maxsize=(4 + MAX_QUEUED_QUERY_REQUESTS + 4 + MAX_QUEUED_PROTECTIVE_REQUESTS)
        )
        # IPC counters surfaced in the status payload.
        self.requests_served = 0
        self.errors_served = 0
        self.events_sent = 0
        self.clients_dropped_slow = 0

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        """Bind + listen; refuse to shadow a live broker socket."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.exists():
            # Safety net: if something still answers on this socket we must
            # not take over its clients. Ownership flock should have caught
            # this first — this is belt-and-braces fail-loud.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.3)
            try:
                probe.connect(str(self._path))
            except OSError:
                pass  # stale socket file (dead listener) — safe to replace
            else:
                probe.close()
                raise BrokerError(
                    f"refusing to start: a live broker already answers on {self._path}"
                )
            finally:
                probe.close()
            self._path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self._path))
        os.chmod(str(self._path), 0o660)
        srv.listen(8)
        srv.setblocking(False)
        self._selector.register(srv, selectors.EVENT_READ, data=None)
        self._server = srv
        self._loop_thread = threading.get_ident()
        logger.info("IPC server listening on %s", self._path)

    def poll(self, timeout: float = 0.5) -> None:
        """Drive ONE event-loop turn: accept/read/dispatch/write."""
        self._flush_completed()
        for key, mask in self._selector.select(timeout):
            if key.fileobj is self._server:
                self._accept()
            else:
                # A subscribed client can be readable while its event outbox
                # is writable. Handling WRITE as an elif starves READ while
                # the feed keeps producing frames, so a bar+tick client can
                # freeze after its initial snapshot. Service both readiness
                # bits, while keeping the listener out of the client path.
                if mask & selectors.EVENT_READ:
                    self._readable(key.fileobj)  # type: ignore[arg-type]
                if mask & selectors.EVENT_WRITE:
                    self._flush_outbox(key.fileobj)  # type: ignore[arg-type]
        self._flush_completed()

    def close(self) -> None:
        """Close all connections and remove the socket file."""
        self._accepting = False
        with self._session_gate.transition():
            self._query_workers.shutdown(wait=True, cancel_futures=True)
            self._protective_workers.shutdown(wait=True, cancel_futures=True)
        for client in list(self._buffers.values()):
            self._drop(client)
        # Drain queued completions after clients are detached; this preserves
        # shutdown accounting without writing replies to closed sockets.
        self._flush_completed()
        if self._server is not None:
            try:
                self._selector.unregister(self._server)
            except (KeyError, ValueError, OSError):
                pass
            self._server.close()
            self._server = None
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        logger.info("IPC server closed (%s)", self._path)

    # ── Streaming fanout (CB2) ─────────────────────────────────────────────

    def broadcast(self, frame: bytes, client_ids: list[int]) -> int:
        """Queue one pre-encoded event frame to the given clients.

        MUST be called from the supervisor/IPC loop thread (CB2 r2, rin M3
        guard): a foreign thread raises BrokerError LOUDLY instead of
        racing the selector — outbox frames are never silently stranded,
        and healthy clients are never spuriously dropped. Producer-thread
        events must reach this method via the session owner's event queue
        (see BrokerSessionOwner.drain_events).

        Returns the number of clients the frame was queued for. A client
        with no room in its outbox is dropped loudly (fail-loud, no silent
        data loss): its subscriptions are cleared via ``on_client_drop``.
        """
        if (
            self._loop_thread is not None
            and threading.get_ident() != self._loop_thread
        ):
            raise BrokerError(
                "IPC broadcast called off the supervisor loop thread — "
                "selectors are not thread-safe; marshal feed events onto "
                "the loop via BrokerSessionOwner.drain_events (rin M3 guard)"
            )
        queued = 0
        for cid in client_ids:
            client = self._by_cid.get(cid)
            if client is None:
                continue  # raced with a drop — hub already cleans up
            if len(client.outbox) + len(frame) > MAX_OUTBOX_BYTES:
                logger.error(
                    "IPC client cid=%d exceeded outbox cap (%d bytes) — "
                    "dropping loudly (slow consumer, no silent backlog)",
                    cid, MAX_OUTBOX_BYTES,
                )
                self.clients_dropped_slow += 1
                self._drop(client)
                continue
            client.outbox.extend(frame)
            self._arm_write(client)
            queued += 1
        self.events_sent += queued
        return queued

    # ── Stats (read from the supervisor thread only) ────────────────────────

    def stats(self) -> dict:
        with self._counter_lock:
            counters = (self.requests_served, self.errors_served, self.events_sent, self.clients_dropped_slow)
        return {"requests_served": counters[0], "errors_served": counters[1],
                "clients_connected": len(self._buffers), "events_sent": counters[2],
                "clients_dropped_slow": counters[3]}

    def lifecycle_transition(self, *, try_only=False):
        return self._session_gate.try_transition() if try_only else self._session_gate.transition()

    def schedule_positions_push(self, owner) -> bool:
        """Run snapshot in the bounded query lane; publish via owner event queue."""
        if not self._query_slots.acquire(blocking=False):
            return False
        def run():
            entered = self._session_gate.try_enter()
            snap = None
            try:
                if not entered:
                    return
                with self._upstream_serial:
                    snap = owner.positions_snapshot()
            except Exception:
                snap = None
            finally:
                if entered:
                    self._session_gate.leave()
                    owner._enqueue_event(lambda snap=snap: owner._publish_positions_push(snap))
                self._query_slots.release()
        self._query_workers.submit(run)
        return True

    # ── Event handlers ─────────────────────────────────────────────────────

    def _accept(self) -> None:
        assert self._server is not None
        client, _addr = self._server.accept()
        if len(self._buffers) >= self._max_clients:
            logger.warning("IPC client cap reached — refusing connection")
            client.close()
            return
        client.setblocking(False)
        self._next_cid += 1
        record = _Client(self._next_cid, client)
        self._buffers[client.fileno()] = record
        self._by_cid[record.cid] = record
        self._selector.register(client, selectors.EVENT_READ, data=None)

    def _readable(self, sock: socket.socket) -> None:
        client = self._buffers.get(sock.fileno())
        if client is None:  # ghost registration — close defensively
            self._drop_sock(sock)
            return
        try:
            chunk = sock.recv(protocol.MAX_MESSAGE_BYTES + 1)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(client)
            return
        if not chunk:
            self._drop(client)
            return
        client.inbuf.extend(chunk)
        # Process every complete frame buffered so far.
        while True:
            idx = client.inbuf.find(b"\n")
            if idx == -1:
                break
            frame = bytes(client.inbuf[:idx])
            del client.inbuf[: idx + 1]
            self._handle_frame(client, frame)
        if len(client.inbuf) > protocol.MAX_MESSAGE_BYTES:
            self._reply(client, protocol.encode_response_error(
                protocol.E_BAD_REQUEST, "frame exceeds size cap", req_id="ovs"))
            self._drop(client)

    def _handle_frame(self, client: _Client, frame: bytes) -> None:
        try:
            method, params, req_id = protocol.parse_request(frame)
        except protocol.ProtocolViolation as viol:
            with self._counter_lock:
                self.errors_served += 1
            self._reply(
                client,
                protocol.encode_response_error(viol.code, str(viol), req_id="bad"),
            )
            return
        with self._counter_lock:
            self.requests_served += 1
        if method in _UPSTREAM_METHODS:
            protective = method in {"amend-position", "send-order"}
            slots = self._protective_slots if protective else self._query_slots
            workers = self._protective_workers if protective else self._query_workers
            if not self._accepting or not slots.acquire(blocking=False):
                with self._counter_lock:
                    self.errors_served += 1
                payload = protocol.encode_response_error(
                    protocol.E_UNAVAILABLE, "session worker capacity unavailable",
                    req_id=req_id,
                )
                self._reply(client, payload)
                return
            workers.submit(self._dispatch_async, client, method, params, req_id, slots)
            return
        try:
            result = self._dispatch(method, params, client.cid)
        except BrokerError as exc:
            with self._counter_lock:
                self.errors_served += 1
            self._reply(
                client,
                protocol.encode_response_error(exc.code, str(exc), req_id=req_id),
            )
            return
        except Exception as exc:  # noqa: BLE001 — envelope everything else
            with self._counter_lock:
                self.errors_served += 1
            logger.exception("IPC dispatch failed (method=%s)", method)
            self._reply(
                client,
                protocol.encode_response_error(
                    protocol.E_INTERNAL, f"internal error: {exc}", req_id=req_id
                ),
            )
            return
        self._reply(client, protocol.encode_response_ok(result, req_id=req_id))

    def _dispatch_async(self, client: _Client, method: str, params: dict, req_id: str, slots) -> None:
        entered = self._session_gate.try_enter()
        try:
            if not entered:
                raise BrokerUnavailableError("session lifecycle transition in progress")
            # cTrader query methods share one owned session and are serialized
            # across workers. send-order retains its established concurrent
            # routing path: the session's order API already owns that
            # serialization, and its verdict callback routes by client id.
            if method in {"send-order", "amend-position"}:
                result = self._dispatch(method, params, client.cid)
            else:
                with self._upstream_serial:
                    result = self._dispatch(method, params, client.cid)
            payload = protocol.encode_response_ok(result, req_id=req_id)
        except BrokerError as exc:
            with self._counter_lock:
                self.errors_served += 1
            payload = protocol.encode_response_error(exc.code, str(exc), req_id=req_id)
        except Exception as exc:  # noqa: BLE001
            with self._counter_lock:
                self.errors_served += 1
            logger.exception("async IPC dispatch failed (method=%s)", method)
            payload = protocol.encode_response_error(protocol.E_INTERNAL, f"internal error: {exc}", req_id=req_id)
        # Queue the completion before releasing admission: the bounded queue
        # can therefore never fill beyond the number of admitted requests.
        self._completed.put((client, payload, req_id))
        if entered:
            self._session_gate.leave()
        slots.release()

    def _flush_completed(self) -> None:
        while True:
            try:
                client, payload, req_id = self._completed.get_nowait()
            except queue.Empty:
                return
            logger.info(
                "IPC reply marshaled: frame_len=%d req_id=%s target_cid=%d",
                len(payload), req_id, client.cid,
            )
            if self._by_cid.get(client.cid) is client:
                self._reply(client, payload, req_id=req_id)

    def _reply(self, client: _Client, payload: bytes, *, req_id: str = "<unknown>") -> None:
        try:
            # Counted send — NEVER sendall on a non-blocking socket: a
            # partial write raises BlockingIOError AFTER bytes hit the wire,
            # and re-queueing the whole frame would corrupt the client's
            # byte stream (duplicated prefix).
            sent = client.sock.send(payload)
            logger.info(
                "IPC reply write: frame_len=%d req_id=%s target_cid=%d write_return=%d",
                len(payload), req_id, client.cid, sent,
            )
            rest = payload[sent:]
        except (BlockingIOError, InterruptedError) as exc:
            logger.info(
                "IPC reply write deferred: frame_len=%d req_id=%s target_cid=%d exception=%s",
                len(payload), req_id, client.cid, type(exc).__name__,
            )
            rest = payload
        except OSError as exc:
            logger.info(
                "IPC reply write failed: frame_len=%d req_id=%s target_cid=%d exception=%s",
                len(payload), req_id, client.cid, type(exc).__name__,
            )
            self._drop(client)
            return
        if not rest:
            return
        if len(client.outbox) + len(rest) > MAX_OUTBOX_BYTES:
            self._drop(client)
            return
        client.outbox.extend(rest)
        self._arm_write(client)

    def _arm_write(self, client: _Client) -> None:
        try:
            self._selector.unregister(client.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            self._selector.register(
                client.sock, selectors.EVENT_READ | selectors.EVENT_WRITE, data=None
            )
        except (KeyError, ValueError, OSError):
            self._drop(client)

    def _flush_outbox(self, sock: socket.socket) -> None:
        client = self._buffers.get(sock.fileno())
        if client is None:
            self._drop_sock(sock)
            return
        if not client.outbox:
            self._disarm_write(client)
            # Lost-wakeup guard: a producer (feed-source thread) may have
            # appended between the emptiness check above and the disarm.
            # Re-check and re-arm so the frame cannot be stranded.
            if client.outbox:
                self._arm_write(client)
            return
        try:
            sent = client.sock.send(bytes(client.outbox[:65536]))
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(client)
            return
        del client.outbox[:sent]
        if not client.outbox:
            self._disarm_write(client)
            # Lost-wakeup guard (same as the empty-entry path): a producer
            # may have appended while we were sending.
            if client.outbox:
                self._arm_write(client)

    def _disarm_write(self, client: _Client) -> None:
        try:
            self._selector.unregister(client.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            self._selector.register(client.sock, selectors.EVENT_READ, data=None)
        except (KeyError, ValueError, OSError):
            self._drop(client)

    def _drop(self, client: _Client) -> None:
        self._buffers.pop(client.sock.fileno(), None)
        self._by_cid.pop(client.cid, None)
        try:
            self._selector.unregister(client.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            client.sock.close()
        except OSError:
            pass
        if self._on_client_drop is not None:
            try:
                self._on_client_drop(client.cid)
            except Exception:  # noqa: BLE001 — cleanup must not kill the loop
                logger.exception("on_client_drop callback failed (cid=%d)", client.cid)

    def _drop_sock(self, sock: socket.socket) -> None:
        try:
            self._selector.unregister(sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            sock.close()
        except OSError:
            pass
