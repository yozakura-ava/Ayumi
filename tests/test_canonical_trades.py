"""Round-trip schema + provenance-flag tests for canonical_trades_v1 output.

Runs the emitter against the real read-only inputs when present; otherwise
skips (CI-safe). Asserts every row carries the full schema and mandatory
provenance quarantines.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DATA_REPO = Path("/home/<user>/projects/Ayumi")
OUT = REPO / "data/exports/canonical_trades_v1.jsonl"
OUT_SHA = REPO / "data/exports/canonical_trades_v1.jsonl.sha256"

REQUIRED_FIELDS = [
    "position_id", "account_id", "symbol", "side", "family",
    "entry_ts", "entry_price", "exit_ts", "exit_price", "lots",
    "realized_pnl_usd", "close_reason", "source", "provenance",
]
VALID_SOURCES = {"server", "reconstructed"}
CONTESTED = 306395478


def _inputs_present() -> bool:
    return (DATA_REPO / "data/exports/ctrader_deals_ACCT_SLOT_A_20261127T201518Z.jsonl").exists()


@pytest.fixture(scope="module")
def rows():
    if not OUT.exists() and _inputs_present():
        subprocess.run(
            ["python3", str(REPO / "scripts/canonical_trades.py")],
            cwd=REPO, check=True, capture_output=True,
        )
    if not OUT.exists():
        pytest.skip("canonical_trades_v1.jsonl not built and inputs unavailable")
    return [json.loads(l) for l in OUT.open() if l.strip()]


def test_output_and_sidecar_exist(rows):
    assert rows
    digest = hashlib.sha256(OUT.read_bytes()).hexdigest()
    assert OUT_SHA.read_text().startswith(digest)


def test_round_trip_schema(rows):
    for r in rows:
        for f in REQUIRED_FIELDS:
            assert f in r, f"row {r.get('position_id')} missing {f}"
        assert r["source"] in VALID_SOURCES
        assert r["side"] in ("buy", "sell")
        assert isinstance(r["provenance"], list)
        assert r["position_id"] > 0


def test_provenance_flags_mandatory(rows):
    by_pid = {r["position_id"]: r for r in rows}
    contested = by_pid[CONTESTED]
    assert "contested" in contested["provenance"]
    assert contested["source"] == "reconstructed"

    for r in rows:
        if r["source"] == "reconstructed":
            assert "reconstructed" in r["provenance"]
        if r["entry_ts"] < "2026-11-24T20:30:00":
            assert "preledger-unvalidated" in r["provenance"]

    # Netting rule: a server position with >1 entry fills merged in-place must be
    # flagged. Current export window contains none (all positions are single
    # entry + single close), so this is a rule-invariant, not an existence check.
    for r in rows:
        if r["source"] == "server" and "netted" in r["provenance"]:
            assert "reconstructed" not in r["provenance"]
    assert not any(r["source"] == "reconstructed" and "netted" in r["provenance"] for r in rows)


def test_no_silent_approximation(rows):
    """Reconstructed rows carry zero invented PnL; server rows carry broker USD."""
    for r in rows:
        if r["source"] == "reconstructed":
            assert r["realized_pnl_usd"] == 0.0
        else:
            assert isinstance(r["realized_pnl_usd"], (int, float))
    assert any(r["source"] == "server" for r in rows)


def _deals(rows_r):
    return [r for r in rows_r if r["source"] == "server"]


def test_closed_server_exit_price_positive(rows):
    """H1: exit_price is the closing deal's own execution_price — always >0 on closed rows."""
    for r in _deals(rows):
        if r["exit_ts"] is not None:
            assert r["exit_price"] is not None and r["exit_price"] > 0, (
                f"row {r['position_id']} closed with exit_price={r['exit_price']}")


def test_no_silent_zero_entry_without_quarantine(rows):
    """H2: server rows must never carry 0.0 entry_price/lots without an explicit flag."""
    for r in _deals(rows):
        zero_entry = (r["entry_price"] == 0.0 or r["lots"] == 0.0)
        if zero_entry:
            assert "entry-unconfirmed" in r["provenance"], (
                f"row {r['position_id']} has zero entry fields but no entry-unconfirmed flag")
        if "netted-partial" in r["provenance"]:
            assert "entry-unconfirmed" not in r["provenance"], (
                f"row {r['position_id']}: netted-partial requires real entry fills")


def test_synthetic_preledger_and_missing_entry():
    """Synthetic fixture: preledger entry quarantined; missing-entry row flagged entry-unconfirmed."""
    import sys
    sys.path.insert(0, str(REPO))
    import canonical_trades as ct

    pre_ms = int(ct.PRELEDGER_CUTOVER.timestamp() * 1000) - 3_600_000  # 1h before cutover
    post_ms = pre_ms + 4 * 3_600_000 * 24
    deals = [
        {  # preledger entry, closed in-window
            "deal_id": 1, "order_id": 1, "position_id": 900001, "volume": 1_000_000,
            "filled_volume": 1_000_000, "symbol_id": 2, "created_ms": pre_ms,
            "executed_ms": pre_ms, "last_update_ms": pre_ms, "execution_price": 1.1000,
            "trade_side": "BUY", "deal_status": "FILLED", "margin_rate": 1.1,
            "commission": -30, "base_to_usd_conversion_rate": 1.0, "money_digits": 2,
            "close_position_detail": None,
        },
        {
            "deal_id": 2, "order_id": 2, "position_id": 900001, "volume": 1_000_000,
            "filled_volume": 1_000_000, "symbol_id": 2, "created_ms": post_ms,
            "executed_ms": post_ms, "last_update_ms": post_ms, "execution_price": 1.1050,
            "trade_side": "SELL", "deal_status": "FILLED", "margin_rate": 1.0,
            "commission": -30, "base_to_usd_conversion_rate": 1.0, "money_digits": 2,
            "close_position_detail": {"entry_price": 1.1000, "gross_profit": 5000,
                                      "swap": 0, "commission": -30, "balance": 1000000,
                                      "closed_volume": 1_000_000, "money_digits": 2},
        },
        {  # entry fill absent: only the close deal is in the export
            "deal_id": 3, "order_id": 3, "position_id": 900002, "volume": 7_700_000,
            "filled_volume": 7_700_000, "symbol_id": 4, "created_ms": post_ms,
            "executed_ms": post_ms, "last_update_ms": post_ms, "execution_price": 159.372,
            "trade_side": "SELL", "deal_status": "FILLED", "margin_rate": 1.0,
            "commission": -347, "base_to_usd_conversion_rate": 1.0, "money_digits": 2,
            "close_position_detail": {"entry_price": 159.27, "gross_profit": 4928,
                                      "swap": -167, "commission": -694, "balance": 1002044,
                                      "closed_volume": 7_700_000, "money_digits": 2},
        },
    ]
    rowz, stats = ct.build_rows(deals, {}, dict(ct.SYMBOL_ID_FALLBACK))
    by_pid = {r["position_id"]: r for r in rowz}

    r1 = by_pid[900001]
    assert "preledger-unvalidated" in r1["provenance"]
    assert r1["exit_price"] == 1.1050  # closing deal's own execution price
    assert r1["realized_pnl_usd"] == 49.70  # 5000 gross - 30 entry - 30 close commission cents

    r2 = by_pid[900002]
    assert "entry-unconfirmed" in r2["provenance"]
    assert "netted-partial" not in r2["provenance"]
    assert r2["entry_price"] == 159.27      # derived from close detail
    assert r2["lots"] == 0.77
    assert r2["exit_price"] == 159.372
    assert stats["entry-unconfirmed"] == 1
