"""Targeted tests for card 21f19906 — one-shot cTrader deal-history exporter.

Scope (HR5): the 21f19906 m2 delta only —
  * strict ISO-8601 UTC parsing: Z / +00:00 accepted, naive timestamps
    REFUSED (books-closed-wrong prevention), garbage refused;
  * export header: EXACT frozen key set, schema+version identity;
  * write_export: versioned JSONL (header + as-served deal rows),
    sha256 sidecar in sha256sum format, atomic (no .tmp left behind),
    digest matches the final file bytes;
  * pull_deals: end-to-end over a real unix socket against the FROZEN
    deals-history wire contract (keyset paging, same-ms straddler);
  * main(): happy path writes the export + prints the digest (exit 0);
    broker down → exit 3; wire violation → exit 4; bad --from → exit 2.

Fully offline: StubBroker in-process socket, fake rows, tmp dirs. No
live broker, no live store, no cTrader session (RULE #1 — the script
under test itself never opens one, and neither do these tests).
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
_REPO = Path(__file__).resolve().parents[2]
_SRC = str(_REPO / "src" / "forex_bot")
_SCRIPTS = str(_REPO / "scripts")
_TESTS_UNIT = str(_REPO / "tests" / "unit")
for _p in (_SRC, _SCRIPTS, _TESTS_UNIT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ctrader_deal_history as cdh  # noqa: E402
from test_deals_history import StubBroker, deal, serve_page  # noqa: E402
from ctrader_broker import protocol  # noqa: E402
from ctrader_broker.client import BrokerClient  # noqa: E402

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

UTC = timezone.utc


# ── Strict timestamp parsing ─────────────────────────────────────────────


def test_iso_to_ms_accepts_z_and_offset() -> None:
    z = cdh.iso_to_ms("2026-11-24T00:00:00Z", flag="--from")
    off = cdh.iso_to_ms("2026-11-24T00:00:00+00:00", flag="--from")
    assert z == off
    expected = int(datetime(2026, 11, 24, tzinfo=UTC).timestamp() * 1000)
    assert z == expected


def test_iso_to_ms_refuses_naive_and_garbage(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cdh.iso_to_ms("2026-11-24T00:00:00", flag="--from")
    assert "explicit UTC offset" in capsys.readouterr().err
    assert excinfo.value.code is not None and excinfo.value.code != 0
    with pytest.raises(SystemExit):
        cdh.iso_to_ms("not-a-date", flag="--to")


# ── Versioned export format ──────────────────────────────────────────────


def test_header_exact_frozen_key_set() -> None:
    header = cdh.build_header(
        account_id=ACCT_SLOT_A,
        from_ms=0,
        to_ms=1000,
        pulled_at_utc="2026-11-27T21:00:00+00:00",
        count=3,
        pages=1,
        as_of="2026-11-27T21:00:00Z",
    )
    assert set(header.keys()) == {
        "schema", "version", "account_id",
        "from_ms", "to_ms", "from_utc", "to_utc",
        "pulled_at_utc", "count", "pages", "as_of", "source",
    }
    assert header["schema"] == "ayumi.ctrader-deals"
    assert header["version"] == 1
    assert header["source"] == "broker-ipc:deals-history"
    assert header["from_utc"].endswith("+00:00")


def test_write_export_versioned_jsonl_and_sha256(tmp_path) -> None:
    rows = [deal(1, 100), deal(2, 100), deal(3, 200)]
    header = cdh.build_header(
        account_id=ACCT_SLOT_A, from_ms=0, to_ms=999,
        pulled_at_utc="2026-11-27T21:00:00+00:00",
        count=len(rows), pages=1, as_of="x",
    )
    path = tmp_path / "ctrader_deals_ACCT_SLOT_A_20261127T210000Z.jsonl"
    digest = cdh.write_export(path, header, rows)

    # sha256 sidecar: sha256sum-compatible "<hex>  <basename>"
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    sidecar = path.with_name(path.name + ".sha256")
    assert sidecar.read_text(encoding="utf-8") == f"{digest}  {path.name}\n"

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 + len(rows)
    first = json.loads(lines[0])
    assert first["schema"] == "ayumi.ctrader-deals" and first["version"] == 1
    assert first["count"] == 3
    # Deal rows AS SERVED — round-trip byte-identical semantics (dict eq).
    served = [json.loads(line) for line in lines[1:]]
    assert served == rows

    # Atomic write: no .tmp litter survives.
    assert not list(tmp_path.glob("*.tmp"))


def test_write_export_overwrite_replaces_cleanly(tmp_path) -> None:
    path = tmp_path / "x.jsonl"
    h = {"schema": "s", "version": 1}
    cdh.write_export(path, h, [deal(1, 100)])
    cdh.write_export(path, h, [deal(2, 200)])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["deal_id"] == 2


# ── pull_deals: end-to-end over a real socket (frozen wire contract) ─────


def test_pull_deals_keyset_pages_over_real_socket(tmp_path) -> None:
    all_rows = [
        deal(1, 1000),
        deal(2, 1000),  # same-ms straddler — keyset cursor must keep it
        deal(3, 2000),
        deal(4, 3000),
    ]

    def handler(method: str, params: dict) -> dict:
        assert method == "deals-history"
        return serve_page(all_rows, params["from_ms"], params["to_ms"],
                          params["limit"], params.get("cursor_deal_id"))

    stub = StubBroker(tmp_path / "b.sock", handler)
    try:
        client = BrokerClient(tmp_path / "b.sock", timeout_s=5.0)
        result = cdh.pull_deals(
            client, from_ms=0, to_ms=10_000, account_id=ACCT_SLOT_A,
            page_limit=2, max_pages=50, timeout_s=5.0,
        )
    finally:
        stub.close()
    assert result["count"] == 4
    assert result["pages"] == 2
    assert [d["deal_id"] for d in result["deals"]] == [1, 2, 3, 4]


# ── main(): exit taxonomy ────────────────────────────────────────────────


def _wire(tmp_path, all_rows):
    def handler(method: str, params: dict) -> dict:
        return serve_page(all_rows, params["from_ms"], params["to_ms"],
                          params["limit"], params.get("cursor_deal_id"))
    return StubBroker(tmp_path / "b.sock", handler)


def test_main_happy_path_writes_export(tmp_path, capsys) -> None:
    all_rows = [deal(1, 1000), deal(2, 2000)]
    stub = _wire(tmp_path, all_rows)
    out_dir = tmp_path / "exports"
    try:
        rc = cdh.main([
            "--socket", str(tmp_path / "b.sock"),
            "--from", "1970-01-01T00:00:00Z",
            "--to", "2030-01-01T00:00:00Z",
            "--account", str(ACCT_SLOT_A),  # card b3a20b79: CLI takes the numeric id (slot tokens resolve via --account default path)
            "--out-dir", str(out_dir),
            "--page-limit", "1",
        ])
    finally:
        stub.close()
    assert rc == 0
    exports = list(out_dir.glob(f"ctrader_deals_{ACCT_SLOT_A}_*.jsonl"))
    assert len(exports) == 1
    digest_line = exports[0].with_name(exports[0].name + ".sha256").read_text()
    assert len(digest_line.split("  ")[0]) == 64
    header = json.loads(exports[0].read_text(encoding="utf-8").splitlines()[0])
    assert header["count"] == 2 and header["account_id"] == ACCT_SLOT_A
    out = capsys.readouterr().out
    assert "wrote 2 deals" in out and "sha256" in out


def test_main_broker_down_exit3(tmp_path, capsys) -> None:
    rc = cdh.main([
        "--socket", str(tmp_path / "missing.sock"),
        "--from", "2026-11-24T00:00:00Z",
        "--to", "2026-11-25T00:00:00Z",
        "--out-dir", str(tmp_path),
    ])
    assert rc == 3
    assert "broker unavailable" in capsys.readouterr().err


def test_main_wire_violation_exit4(tmp_path, capsys) -> None:
    # Reply missing the deals list → client contract violation → exit 4.
    stub = StubBroker(
        tmp_path / "b.sock",
        lambda m, p: {"from_ms": 0, "to_ms": 9, "count": 0,
                      "has_more": False, "next_from_ms": None,
                      "next_deal_id": None, "as_of": "x"},
    )
    try:
        rc = cdh.main([
            "--socket", str(tmp_path / "b.sock"),
            "--from", "1970-01-01T00:00:00Z",
            "--to", "2030-01-01T00:00:00Z",
            "--out-dir", str(tmp_path),
        ])
    finally:
        stub.close()
    assert rc == 4
    assert "wire-contract violation" in capsys.readouterr().err


def test_main_bad_from_exit2(capsys) -> None:
    with pytest.raises(SystemExit):
        cdh.main(["--from", "yesterday"])
    assert "ISO-8601" in capsys.readouterr().err


def test_main_to_before_from_exit2(capsys) -> None:
    rc = cdh.main([
        "--from", "2026-11-25T00:00:00Z",
        "--to", "2026-11-24T00:00:00Z",
        "--out-dir", str("/tmp"),
    ])
    assert rc == 2
    assert "--to is before --from" in capsys.readouterr().err


def test_export_defaults_pin_documented_window() -> None:
    # The dispatch envelope pins the books-closing window start; the
    # default --from must stay 2026-11-24T00:00:00Z (card 21f19906 AC2).
    assert cdh.DEFAULT_FROM_ISO == "2026-11-24T00:00:00Z"
    assert cdh.iso_to_ms(cdh.DEFAULT_FROM_ISO, flag="--from") == int(
        datetime(2026, 11, 24, tzinfo=UTC).timestamp() * 1000
    )
    # Page cap sanity: exporter defaults ride the protocol caps.
    assert protocol.MAX_DEALS_PER_PAGE == 100
