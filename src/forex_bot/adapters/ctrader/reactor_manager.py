"""Shared Twisted reactor manager for cTrader Open API clients.

Twisted's reactor is a singleton that can only start once per process.
When multiple clients (e.g. CTraderOpenApiClient and OpenApiSpotFeed)
manage the reactor independently, stopping it in one client causes
ReactorNotRestartable in the other.

This module provides a process-level singleton that starts the reactor
exactly once in a daemon thread.  No stop() method is exposed — the
reactor lives for the entire process lifetime.
"""

import logging
import threading
from collections import deque

from ctrader_open_api import Client
from ctrader_open_api.tcpProtocol import TcpProtocol
from twisted.internet import reactor

logger = logging.getLogger(__name__)


class IsolatedTcpProtocol(TcpProtocol):
    """TcpProtocol with per-instance send state (card 83bab7b8 defect fix).

    Upstream ctrader_open_api 0.9.2.post1 declares ``_send_queue``,
    ``_send_task`` and ``_lastSendMessageTime`` as CLASS attributes, so
    every protocol instance in one process shares a single send deque:
    with two live connections, either connection's flush loop can pop and
    transmit the other connection's queued request over the wrong socket.
    The response then returns on that wrong socket, where the issuing
    client's ``Client._responseDeferreds`` (a per-client dict) has no
    matching id — the request's owner times out (live evidence: the
    daemon's secondary app-auth timeouts, journal 2026-11-27 18:24Z+).

    Instance-level attributes restore one-queue-per-connection semantics.
    The upstream class attributes remain (other SDK users are unaffected)
    but instances of this subclass never touch them. Single-connection
    behavior is identical: one instance drains its own queue with its own
    flush task.
    """

    def __init__(self) -> None:
        self._send_queue: deque = deque()
        self._send_task = None
        self._lastSendMessageTime = None
        super().__init__()


def build_ctrader_client(host: str, port: int) -> Client:
    """Build an SDK Client with isolated per-instance protocol state.

    The ONLY sanctioned Client constructor in this codebase (card
    83bab7b8): a raw ``Client(host, port, TcpProtocol)`` shares the
    upstream class-level send deque across every connection in the
    process and cross-routes queued requests between concurrent
    connections. All construction sites (adapters session, connection,
    open_api_client) MUST go through this seam.
    """
    return Client(host, port, IsolatedTcpProtocol)


class ReactorManager:
    """Singleton that ensures the Twisted reactor runs exactly once."""

    _instance: "ReactorManager | None" = None
    _init_lock = threading.Lock()

    def __new__(cls) -> "ReactorManager":
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._start_lock = threading.Lock()
                    cls._instance._started = False
                    cls._instance._thread: threading.Thread | None = None
        return cls._instance

    def ensure_running(self) -> None:
        """Start the reactor in a daemon thread if not already running.

        Thread-safe: a threading.Lock guards the check-and-start sequence
        so that concurrent callers cannot race to start the reactor twice.
        """
        # Fast path — already started by us or already running externally
        if self._started and reactor.running:
            return

        with self._start_lock:
            if self._started and reactor.running:
                return

            if reactor.running:
                # Reactor was started externally (e.g. another library).
                self._started = True
                logger.info("Reactor already running externally — adopting")
                return

            self._thread = threading.Thread(
                target=reactor.run,
                kwargs={"installSignalHandlers": False},
                name="twisted-reactor",
                daemon=True,
            )
            self._thread.start()
            self._started = True
            logger.info("Twisted reactor started in daemon thread (process-lifetime)")

    @property
    def is_running(self) -> bool:
        return reactor.running
