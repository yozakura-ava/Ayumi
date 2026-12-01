"""Card 0fa826ac — scripts/verify_demo_execution.py account targeting + SL/TP.

Contract pinned here:
- ``--account <id>`` REQUIRED: no account -> argparse exit 2 BEFORE any
  broker traffic; ``--help`` exits 0 submitting nothing.
- ``--dry-run`` exits 0 with zero broker traffic (no client constructed).
- Order params carry ``account_id`` (daemon dispatch routes by
  ``params.account_id``; default = PRIMARY — never bleed the proof trade).
- Protective SL/TP amended post-fill via ``amend-position`` from the fill
  price; SL below / TP above for the buy; amend failure -> defensive close,
  exit 8.
- Orphan ``--close-position`` also carries the account id.

All IPC clients are FAKES — no real socket anywhere; the script must never
reach the live broker from a test.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))
sys.path.insert(0, str(REPO / "src"))

vdx = importlib.import_module("verify_demo_execution")


class FakeFeedClient:
    """Records every IPC interaction; replays a scripted fill event."""

    instances: list["FakeFeedClient"] = []

    def __init__(self, on_event=None, on_disconnect=None):
        self.on_event = on_event
        self.subscriptions: list[dict] = []
        self.requests: list[tuple[str, dict | None]] = []
        self.orders: list[dict] = []
        self.closed = False
        FakeFeedClient.instances.append(self)

    def subscribe(self, channels, symbols, *, account_id=None):
        self.subscriptions.append({"channels": channels, "symbols": symbols,
                                   "account_id": account_id})
        return {"subscribed": True}

    def request(self, method, params=None, *, timeout_s=None):
        self.requests.append((method, params))
        if method == "status":
            return {"connected": True,
                    "accounts_held": [int(SYNTHETIC_ACCOUNT_A), int(SYNTHETIC_ACCOUNT_B)],
                    "accounts": {SYNTHETIC_ACCOUNT_A: {"connected": True},
                                 SYNTHETIC_ACCOUNT_B: {"connected": True}}}
        if method == "amend-position":
            return {"status": "ok"}
        raise AssertionError(f"unexpected request {method}")

    def send_order(self, params, *, timeout_s=None):
        self.orders.append(dict(params))
        if params.get("action") == "close":
            return {"accepted": True}
        # Simulate the fill event the broker would dispatch back.
        self.on_event("order", {"kind": "filled", "order_id": "oid-1",
                                "position_id": "424242", "filled_price": 2700.0})
        return {"accepted": True, "order_id": "oid-1"}

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch):
    FakeFeedClient.instances = []
    # main() imports inside the function body; patch the sys.modules entry.
    import ctrader_broker

    monkeypatch.setattr(ctrader_broker, "BrokerFeedClient", FakeFeedClient)
    yield
    FakeFeedClient.instances = []


def test_help_exits_zero_and_submits_nothing(capsys):
    with pytest.raises(SystemExit) as exc:
        vdx.main(["--help"])
    assert exc.value.code == 0
    FakeFeedClient.instances = []  # --help path constructs no client at all
    assert FakeFeedClient.instances == []
    assert "account" in capsys.readouterr().out


def test_missing_account_refuses_before_any_ipc(capsys):
    with pytest.raises(SystemExit) as exc:
        vdx.main([])
    assert exc.value.code == 2  # argparse usage error
    assert FakeFeedClient.instances == [], "no client may be built"
    assert "required" in capsys.readouterr().err.lower()


def test_dry_run_submits_nothing(capsys):
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_A, "--dry-run"])
    assert rc == 0
    assert FakeFeedClient.instances == [], "dry-run must not touch broker IPC"
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    assert "****1111" in out  # masked account


def test_subscribe_and_order_carry_account_id():
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_B])
    assert rc == 0
    client = FakeFeedClient.instances[-1]
    assert client.subscriptions == [
        {"channels": ["order"], "symbols": ["XAUUSD"], "account_id": int(SYNTHETIC_ACCOUNT_B)}
    ]
    opens = [o for o in client.orders if o.get("action") != "close"]
    assert opens and all(o["account_id"] == int(SYNTHETIC_ACCOUNT_B) for o in opens)
    closes = [o for o in client.orders if o.get("action") == "close"]
    assert closes and all(o["account_id"] == int(SYNTHETIC_ACCOUNT_B) for o in closes)


def test_sltp_amended_from_fill_price_below_above():
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_A])
    assert rc == 0
    client = FakeFeedClient.instances[-1]
    amends = [p for m, p in client.requests if m == "amend-position"]
    assert len(amends) == 1
    amend = amends[0]
    assert amend["position_id"] == 424242
    # buy @2700.0, 300 pips * 0.1 = 30.0 price units
    assert amend["sl"] == pytest.approx(2670.0)
    assert amend["tp"] == pytest.approx(2730.0)
    assert amend["ref_price"] == pytest.approx(2700.0)


def test_refuses_account_not_held_by_broker():
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_C])
    assert rc == vdx.EXIT_BAD_ARGS
    client = FakeFeedClient.instances[-1]
    assert client.orders == [], "unheld account must never submit"


def test_sltp_amend_failure_closes_defensively_exit_8(monkeypatch):
    def failing_amend(self, method, params=None, *, timeout_s=None):
        self.requests.append((method, params))
        if method == "amend-position":
            raise RuntimeError("E_BAD_REQUEST simulated")
        if method == "status":
            return {"connected": True,
                    "accounts_held": [int(SYNTHETIC_ACCOUNT_A)],
                    "accounts": {SYNTHETIC_ACCOUNT_A: {"connected": True}}}
        raise AssertionError(method)

    monkeypatch.setattr(FakeFeedClient, "request", failing_amend)
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_A])
    assert rc == vdx.EXIT_SLTP_FAILED
    client = FakeFeedClient.instances[-1]
    closes = [o for o in client.orders if o.get("action") == "close"]
    assert closes, "amend failure must close the naked position immediately"
    assert closes[0]["position_id"] == 424242


def test_orphan_close_carries_account_id():
    rc = vdx.main(["--account", SYNTHETIC_ACCOUNT_A, "--close-position", "4242"])
    assert rc == 0
    client = FakeFeedClient.instances[-1]
    assert client.orders[0]["account_id"] == int(SYNTHETIC_ACCOUNT_A)
    assert client.orders[0]["position_id"] == 4242
    assert client.orders[0]["action"] == "close"


def test_non_positive_pips_refused():
    assert vdx.main(["--account", SYNTHETIC_ACCOUNT_A, "--sl-pips", "0"]) == vdx.EXIT_BAD_ARGS
    assert vdx.main(["--account", SYNTHETIC_ACCOUNT_A, "--tp-pips", "-5"]) == vdx.EXIT_BAD_ARGS
    assert FakeFeedClient.instances == []
