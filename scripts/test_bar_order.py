#!/usr/bin/env python3
"""Quick test: check bar ordering from cTrader API."""

import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src" / "forex_bot"))
load_dotenv(PROJECT_ROOT / ".env")

from ctrader_broker.config import default_root  # noqa: E402

from adapters.ctrader.credential_store import CredentialStore  # noqa: E402
from adapters.ctrader.credentials import CredentialError  # noqa: E402
from adapters.ctrader.open_api_client import CTraderOpenApiClient  # noqa: E402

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
    for name in ("client_id", "client_secret", "access_token")
    if not getattr(_creds, name)
]
if _missing or not _creds.account_id:
    sys.exit(
        f"cTrader credential store incomplete: missing {', '.join(_missing or ['account_id'])}"
    )

client = CTraderOpenApiClient(
    client_id=_creds.client_id,
    client_secret=_creds.client_secret,
    access_token=_creds.access_token,
    account_id=_creds.account_id,
)
client.connect()

now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
from_ms = now_ms - 86400000  # 1 day ago

bars = client.get_trendbars(symbol_id=2, period="M1", from_ts=from_ms, to_ts=now_ms, max_bars=5)
print(f"Got {len(bars)} bars")
for b in bars:
    ts = b["timestamp"]
    print(
        f"  ts_ms={ts} -> {datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M')} close={b['close']}"  # noqa: E501
    )

if len(bars) >= 2:
    if bars[0]["timestamp"] < bars[-1]["timestamp"]:
        print("ORDER: ASCENDING (oldest first)")
    else:
        print("ORDER: DESCENDING (newest first)")

client.disconnect()
