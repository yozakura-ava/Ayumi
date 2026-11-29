#!/usr/bin/env python3
"""Live test fire: send a real micro-order to cTrader to verify the signal->order chain."""

import logging
import os
import sys
import time

sys.path.insert(0, "src/forex_bot")
os.chdir("$AYUMI_ROOT")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s")

from dotenv import load_dotenv

load_dotenv(".env")

from adapters.ctrader.credential_store import CredentialStore
from adapters.ctrader.credentials import CredentialError
from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed
from ctrader_broker.config import default_root

# Credentials come from the canonical store (RULE #2) — env vars are a
# legacy bootstrap surface and are never read here (card a41a7329). The
# store anchors to the canonical broker root (AYUMI_BROKER_ROOT override,
# else /home/<user>/projects/Ayumi) — the same store the broker reads.
# Missing/empty store fails loudly — no silent empty-value fallthrough.
_store = CredentialStore(env_path=str(default_root() / ".env"))
try:
    _creds = _store.get()
except (RuntimeError, CredentialError) as exc:
    sys.exit(f"cTrader credentials unavailable (credential store load failed): {exc}")
_missing = [
    name
    for name in ("client_id", "client_secret", "access_token", "refresh_token")
    if not getattr(_creds, name)
]
if _missing or not _creds.account_id:
    sys.exit(
        f"cTrader credential store incomplete: missing {', '.join(_missing or ['account_id'])}"
    )

account_id = _creds.account_id
client_id = _creds.client_id
client_secret = _creds.client_secret
access_token = _creds.access_token
refresh_token = _creds.refresh_token

print(f"Token: {access_token[:12]}...")
print(f"Account: {account_id}")

# Use the HOST from .env or default — check if it's demo
host = os.environ.get("CTRADER_HOST", "demo.ctraderapi.com")
print(f"Host: {host}")

feed = OpenApiSpotFeed(
    ctid_account_id=account_id,
    client_id=client_id,
    client_secret=client_secret,
    access_token=access_token,
    refresh_token=refresh_token,
    host=host,
    port=5035,
)

print("Connecting to cTrader...")
started = feed.start(auto_subscribe=["GBPUSD"])
if not started:
    print("FAILED — retrying after 10s pause")
    time.sleep(10)
    started = feed.start(auto_subscribe=["GBPUSD"])

if not started:
    print("FAILED twice. Aborting.")
    sys.exit(1)

print("Connected! Waiting for ticks...")
time.sleep(8)

gbpusd_id = feed.resolve_symbol_id("GBPUSD")
print(f"GBPUSD symbol_id={gbpusd_id}")

from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOATradeSide

print("\n>>> FIRING: BUY GBPUSD 1000 units (0.01 lots) <<<")
order = feed.new_order(
    symbol_id=gbpusd_id,
    side=ProtoOATradeSide.BUY,
    volume=100000,
    comment="AYUMI_TEST_FIRE",
    timeout=20,
)

s = str(order.status)
print(f"\n{'=' * 50}")
print(f"STATUS:    {s}")
print(f"ORDER_ID:  {getattr(order, 'order_id', 'N/A')}")
print(f"REASON:    {getattr(order, 'reason', 'N/A')}")
print(f"DIRECTION: {getattr(order, 'direction', 'N/A')}")
print(f"{'=' * 50}")

if "FILLED" in s:
    print("LIVE TEST FIRE PASSED!")
elif "PENDING" in s:
    print("SENT - waiting for late fill...")
    time.sleep(10)
    print(f"   Final: {order.status}")
elif "REJECTED" in s:
    print(f"REJECTED: {getattr(order, 'reason', '?')}")
elif "TIMEOUT" in s:
    print("TIMEOUT")
    time.sleep(10)
    print(f"   Late: {order.status}")

time.sleep(2)
feed.stop()
print("Done. Check cTrader terminal.")
