#!/usr/bin/env python3
"""Card 83bab7b8 LEG-2: live dual-session app-auth routing probe.

Fresh process reproducing the daemon's dual topology: TWO SDK Client
connections on the shared reactor, BOTH application-authenticating with
the same client_id/secret read at runtime from the FTMO credential store.

Defect (pre-fix): the secondary connection's app_auth times out — the
upstream ``TcpProtocol`` shares ONE class-level send deque across all
protocol instances in the process, so the first connection's flush loop
transmits the second connection's queued request over the wrong socket
(root cause + evidence: tests/unit/ctrader_broker/test_dual_session_routing.py).
Expected verdicts:
    pre-fix  (probe reports protocol_state=upstream): SESSION_B APP_AUTH
             TIMEOUT → defect reproduced.
    post-fix (protocol_state=isolated): BOTH app-auths complete in one
             process while the first connection stays live.

RED LINES honored by construction:
- APP-AUTH ONLY: ``ProtoOAApplicationAuthReq`` +
  ``ProtoOAGetAccountListByAccessTokenReq``. ``ProtoOAAccountAuthReq`` is
  NEVER imported or sent — account-auth on a daemon-held account
  (ACCT_SLOT_A / ACCT_SLOT_B) silently evicts the daemon's session.
- No credential material is ever printed, logged or dumped (HR55): the
  store is read at runtime and values flow straight into the requests.
- Read-only wrt the live service tree and the broker service.

Usage:
    python scripts/diagnostics/dual_session_appauth_probe.py \
        [--store ABS/PATH/TO/.credentials.ftmo] [--host H] [--port P] \
        [--timeout S] [--skip-account-list]

Exit codes: 0 = both app-auths completed; 2 = defect reproduced
(secondary app-auth timed out); 1 = other failure.
Output: verdict lines + per-leg timings ONLY (no secrets).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from threading import Event

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "forex_bot"))

DEFAULT_STORE = "/home/<user>/projects/Ayumi/data/.credentials.ftmo"
CONNECT_TIMEOUT = 15.0


def _connect(reactor, build_client, host: str, port: int, timeout: float, name: str):
    """TCP-connect one client; returns the Client or None."""
    from ctrader_open_api import Client  # noqa: F401 — type only
    client = build_client(host, port)
    connected = Event()
    client.setConnectedCallback(lambda _client: connected.set())
    t0 = time.monotonic()
    reactor.callFromThread(client.startService)
    if not connected.wait(timeout=timeout):
        print(f"{name} TCP_CONNECT: TIMEOUT ({timeout:.0f}s)")
        return None
    print(f"{name} TCP_CONNECT: ok ({(time.monotonic() - t0) * 1000:.0f} ms)")
    return client


def _app_auth(reactor, client, timeout: float, name: str, creds_getter) -> bool:
    """Application-auth this client (ProtoOAApplicationAuthReq ONLY)."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import ProtoOAApplicationAuthReq

    creds = creds_getter()
    req = ProtoOAApplicationAuthReq(
        clientId=creds.client_id,
        clientSecret=creds.client_secret,
    )
    done = Event()
    outcome: dict = {}

    def _ok(res) -> None:
        outcome["res"] = res
        done.set()

    def _err(failure) -> None:
        outcome["err"] = failure
        done.set()

    t0 = time.monotonic()

    def _send() -> None:
        d = client.send(req, clientMsgId="app_auth", responseTimeoutInSeconds=timeout)
        d.addCallbacks(_ok, _err)

    reactor.callFromThread(_send)
    if not done.wait(timeout=timeout + 5):
        print(f"{name} APP_AUTH: TIMEOUT — no response within {timeout:.0f}s "
              f"(waited {time.monotonic() - t0:.2f}s)")
        return False
    elapsed = time.monotonic() - t0
    if "err" in outcome:
        failure = outcome["err"]
        try:
            detail = failure.getErrorMessage()
        except Exception:
            detail = type(failure.value).__name__ if hasattr(failure, "value") else str(failure)
        print(f"{name} APP_AUTH: ERRBACK after {elapsed:.2f}s: {detail}")
        return False
    print(f"{name} APP_AUTH: ok ({elapsed * 1000:.0f} ms)")
    return True


def _account_list(reactor, client, timeout: float, name: str, creds_getter) -> bool:
    """Token-scope leg: ProtoOAGetAccountListByAccessTokenReq (APP-scoped,
    never claims an account session). Prints the account COUNT only."""
    from ctrader_open_api.messages.OpenApiMessages_pb2 import (
        ProtoOAGetAccountListByAccessTokenReq,
    )
    from ctrader_open_api.protobuf import Protobuf

    req = ProtoOAGetAccountListByAccessTokenReq(accessToken=creds_getter().access_token)
    done = Event()
    outcome: dict = {}

    def _ok(res) -> None:
        outcome["res"] = res
        done.set()

    def _err(failure) -> None:
        outcome["err"] = failure
        done.set()

    t0 = time.monotonic()

    def _send() -> None:
        d = client.send(
            req,
            clientMsgId=f"acct_list_{name.lower()}",
            responseTimeoutInSeconds=timeout,
        )
        d.addCallbacks(_ok, _err)

    reactor.callFromThread(_send)
    if not done.wait(timeout=timeout + 5):
        print(f"{name} ACCOUNT_LIST: TIMEOUT")
        return False
    elapsed = time.monotonic() - t0
    if "err" in outcome:
        print(f"{name} ACCOUNT_LIST: ERRBACK after {elapsed:.2f}s")
        return False
    try:
        payload = Protobuf.extract(outcome["res"])
        n = len(getattr(payload, "ctidTraderAccountId", []))
    except Exception:
        n = -1
    print(f"{name} ACCOUNT_LIST: ok ({elapsed * 1000:.0f} ms, accounts={n})")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--store", default=DEFAULT_STORE,
                        help="absolute path to the KEY=value FTMO credential store")
    parser.add_argument("--host", default="demo.ctraderapi.com")
    parser.add_argument("--port", type=int, default=5035)
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="per-request app-auth response timeout (daemon uses 15)")
    parser.add_argument("--skip-account-list", action="store_true")
    args = parser.parse_args()

    # Production seam with pre-fix fallback: post-fix every Client in this
    # codebase is built via reactor_manager.build_ctrader_client (isolated
    # per-instance protocol state); pre-fix that symbol does not exist and
    # the probe runs against the raw upstream TcpProtocol.
    try:
        from adapters.ctrader.reactor_manager import build_ctrader_client
        protocol_state = "isolated (card 83bab7b8 fix present)"
    except ImportError:
        from ctrader_open_api import Client, TcpProtocol  # noqa: F401 — Client used in fallback

        def build_ctrader_client(host: str, port: int):  # noqa: F811 — seam fallback
            return Client(host, port, TcpProtocol)

        protocol_state = "upstream shared-queue TcpProtocol (pre-fix)"

    from adapters.ctrader.reactor_manager import ReactorManager
    from ctrader_broker.service import KeyValueCredentialStore
    from twisted.internet import reactor

    store = KeyValueCredentialStore(Path(args.store))

    def creds_getter():
        """Fresh runtime read per leg; values are NEVER logged or printed."""
        return store.get()

    ReactorManager().ensure_running()
    print(f"protocol_state: {protocol_state}")
    print(f"host: {args.host}:{args.port}  app_auth_timeout: {args.timeout:.0f}s")

    results: dict[str, bool] = {}

    # Session A connects and app-auths FIRST, then STAYS LIVE — the daemon's
    # primary. Session B app-auths only afterwards, exactly like the daemon's
    # secondary (the live-observed defect window).
    client_a = _connect(reactor, build_ctrader_client, args.host, args.port, CONNECT_TIMEOUT, "SESSION_A")
    if client_a is None:
        print("VERDICT: INCOMPLETE (session A TCP failure)")
        return 1
    results["a_app_auth"] = _app_auth(reactor, client_a, args.timeout, "SESSION_A", creds_getter)
    if not results["a_app_auth"]:
        print("VERDICT: INCOMPLETE (session A app-auth failure)")
        return 1

    client_b = _connect(reactor, build_ctrader_client, args.host, args.port, CONNECT_TIMEOUT, "SESSION_B")
    if client_b is None:
        print("VERDICT: INCOMPLETE (session B TCP failure)")
        return 1
    results["b_app_auth"] = _app_auth(reactor, client_b, args.timeout, "SESSION_B", creds_getter)

    if results["a_app_auth"] and results["b_app_auth"] and not args.skip_account_list:
        results["a_acct_list"] = _account_list(reactor, client_a, args.timeout, "SESSION_A", creds_getter)
        results["b_acct_list"] = _account_list(reactor, client_b, args.timeout, "SESSION_B", creds_getter)

    for client in (client_a, client_b):
        try:
            reactor.callFromThread(client.stopService)
        except Exception:
            pass

    print("== VERDICT ==")
    print(f"protocol_state: {protocol_state}")
    print(f"session_a_app_auth: {'ok' if results.get('a_app_auth') else 'FAILED'}")
    print(f"session_b_app_auth: {'ok' if results.get('b_app_auth') else 'TIMEOUT/FAILED'}")
    if not args.skip_account_list:
        for leg in ("a_acct_list", "b_acct_list"):
            if leg in results:
                print(f"{leg}: {'ok' if results[leg] else 'FAILED'}")

    if results.get("a_app_auth") and results.get("b_app_auth"):
        print("DEFECT VERDICT: NOT REPRODUCED — both app-auths completed with "
              "the first connection live (expected post-fix).")
        return 0
    if results.get("a_app_auth") and not results.get("b_app_auth"):
        print("DEFECT VERDICT: REPRODUCED — secondary app-auth timed out with "
              "the first connection live (card 83bab7b8).")
        return 2
    print("DEFECT VERDICT: INCONCLUSIVE (see leg results above)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
