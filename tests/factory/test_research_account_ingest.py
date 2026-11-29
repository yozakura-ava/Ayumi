"""Research-account ingest + observation report tests — card 0edac594 (P4-C1).

Covers the checklist's named assertions (data/build-checklists/
0edac594-cfd8-481f-bf5e-2b4e5d079f14-build.json):

* staged-fixture ingest round-trip (row counts + symbol/timeframe metadata)
* idempotent re-ingest (one row per bar/fill after double ingest)
* malformed staged config fails loud naming file + field
* mock-only live-endpoint refusal raises BEFORE any socket opens (socket
  construction is monkeypatched fail-closed — a socket attempt fails the test)
* per-strategy report rows (trade count, PnL, win rate, max drawdown) match
  hand-computed seed fixtures, incl. an open-fill-only strategy
* empty store renders the explicit zero state and exits 0
* max-drawdown edge: zero-length and single-row series return 0.0
* ``--account-id`` is REQUIRED on the ingest CLI (no default, SystemExit 2)

SESSION GATE: mock-only — zero network IO, staged fixtures only, every store
lands under pytest tmp_path (never repo data/).
"""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPORT_SCRIPT = _REPO_ROOT / "scripts" / "factory" / "research_observation_report.py"

_spec = importlib.util.spec_from_file_location(
    "research_observation_report_card0edac594", _REPORT_SCRIPT
)
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)
# The report module imports the ingest module by canonical name; reuse that
# exact copy so both CLIs under test share one module instance.
ingest = sys.modules["research_account_ingest"]

ACCOUNT = "research-mock-001"


# ---------------------------------------------------------------------------
# staged fixtures (mock:// endpoint — the only accepted shape)
# ---------------------------------------------------------------------------


def bars_doc() -> dict:
    return {
        "schema": ingest.BARS_SCHEMA,
        "endpoint": "mock://staged-fixture",
        "bars": [
            {
                "symbol": "EURUSD",
                "timeframe": "M5",
                "ts": "2026-11-26T10:00:00Z",
                "open": 1.0500,
                "high": 1.0510,
                "low": 1.0495,
                "close": 1.0505,
                "volume": 120.0,
            },
            {
                "symbol": "EURUSD",
                "timeframe": "M5",
                "ts": "2026-11-26T10:05:00Z",
                "open": 1.0505,
                "high": 1.0520,
                "low": 1.0500,
                "close": 1.0515,
                "volume": 98.0,
            },
            {
                "symbol": "XAUUSD",
                "timeframe": "M15",
                "ts": "2026-11-26T10:00:00Z",
                "open": 2640.0,
                "high": 2641.5,
                "low": 2639.0,
                "close": 2641.0,
            },
        ],
    }


def fills_doc() -> dict:
    return {
        "schema": ingest.FILLS_SCHEMA,
        "endpoint": "mock://staged-fixture",
        "fills": [
            {
                "fill_id": "f-001",
                "strategy_id": "dc-rsi-m5-eurusd",
                "symbol": "EURUSD",
                "side": "buy",
                "qty": 0.1,
                "price": 1.0500,
                "pnl": 100.0,
                "ts": "2026-11-26T10:05:00Z",
            },
            {
                "fill_id": "f-002",
                "strategy_id": "dc-rsi-m5-eurusd",
                "symbol": "EURUSD",
                "side": "sell",
                "qty": 0.1,
                "price": 1.0496,
                "pnl": -40.0,
                "ts": "2026-11-26T10:30:00Z",
            },
            {
                "fill_id": "f-003",
                "strategy_id": "dc-rsi-m5-eurusd",
                "symbol": "EURUSD",
                "side": "buy",
                "qty": 0.1,
                "price": 1.0510,
                "pnl": 60.0,
                "ts": "2026-11-26T11:00:00Z",
            },
            {
                "fill_id": "f-010",
                "strategy_id": "kz-adx-m15-xauusd",
                "symbol": "XAUUSD",
                "side": "sell",
                "qty": 0.02,
                "price": 2640.5,
                "pnl": -25.0,
                "ts": "2026-11-26T10:10:00Z",
            },
            {
                "fill_id": "f-011",
                "strategy_id": "kz-adx-m15-xauusd",
                "symbol": "XAUUSD",
                "side": "buy",
                "qty": 0.02,
                "price": 2644.0,
                "pnl": 35.0,
                "ts": "2026-11-26T10:45:00Z",
            },
            # open fill — no realized pnl yet
            {
                "fill_id": "f-020",
                "strategy_id": "open-only-strat",
                "symbol": "EURUSD",
                "side": "buy",
                "qty": 0.1,
                "price": 1.0500,
                "ts": "2026-11-26T09:00:00Z",
            },
        ],
    }


def _write_yaml(tmp_path: Path, name: str, doc: dict) -> Path:
    p = tmp_path / name
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return p


def _seed_store(tmp_path: Path) -> Path:
    """Ingest both staged fixtures into a tmp store; return the store path."""
    store_path = tmp_path / "research.duckdb"
    store = ingest.ResearchAccountStore(store_path)
    bars_path = _write_yaml(tmp_path, "bars.yaml", bars_doc())
    fills_path = _write_yaml(tmp_path, "fills.yaml", fills_doc())
    store.ingest_bars(ingest.load_staged_bars(bars_path), bars_path, account_id=ACCOUNT)
    store.ingest_fills(
        ingest.load_staged_fills(fills_path), fills_path, account_id=ACCOUNT
    )
    return store_path


# ---------------------------------------------------------------------------
# ingest round-trip + idempotence
# ---------------------------------------------------------------------------


def test_staged_fixture_roundtrip(tmp_path):
    store_path = tmp_path / "research.duckdb"
    store = ingest.ResearchAccountStore(store_path)
    bars_path = _write_yaml(tmp_path, "bars.yaml", bars_doc())
    fills_path = _write_yaml(tmp_path, "fills.yaml", fills_doc())

    n_bars = store.ingest_bars(
        ingest.load_staged_bars(bars_path), bars_path, account_id=ACCOUNT
    )
    n_fills = store.ingest_fills(
        ingest.load_staged_fills(fills_path), fills_path, account_id=ACCOUNT
    )
    assert (n_bars, n_fills) == (3, 6)

    bars = store.fetch_bars(account_id=ACCOUNT)
    assert len(bars) == 3
    assert {b["symbol"] for b in bars} == {"EURUSD", "XAUUSD"}
    assert {b["timeframe"] for b in bars} == {"M5", "M15"}
    assert all(b["account_id"] == ACCOUNT for b in bars)
    eurusd_m5 = [b for b in bars if b["symbol"] == "EURUSD" and b["timeframe"] == "M5"]
    assert len(eurusd_m5) == 2

    fills = store.fetch_fills(account_id=ACCOUNT)
    assert len(fills) == 6
    assert {f["strategy_id"] for f in fills} == {
        "dc-rsi-m5-eurusd",
        "kz-adx-m15-xauusd",
        "open-only-strat",
    }
    assert all(f["account_id"] == ACCOUNT for f in fills)
    assert {f["side"] for f in fills} == {"buy", "sell"}
    # open fill carries NULL pnl
    open_fill = [f for f in fills if f["fill_id"] == "f-020"][0]
    assert open_fill["pnl"] is None


def test_double_ingest_idempotent(tmp_path):
    store_path = tmp_path / "research.duckdb"
    store = ingest.ResearchAccountStore(store_path)
    bars_path = _write_yaml(tmp_path, "bars.yaml", bars_doc())
    fills_path = _write_yaml(tmp_path, "fills.yaml", fills_doc())
    bars_doc_loaded = ingest.load_staged_bars(bars_path)
    fills_doc_loaded = ingest.load_staged_fills(fills_path)

    store.ingest_bars(bars_doc_loaded, bars_path, account_id=ACCOUNT)
    store.ingest_fills(fills_doc_loaded, fills_path, account_id=ACCOUNT)
    # re-ingest the SAME staged files a second time
    n_bars = store.ingest_bars(bars_doc_loaded, bars_path, account_id=ACCOUNT)
    n_fills = store.ingest_fills(fills_doc_loaded, fills_path, account_id=ACCOUNT)

    assert (n_bars, n_fills) == (3, 6)
    assert len(store.fetch_bars()) == 3  # one row per bar, not six
    assert len(store.fetch_fills()) == 6
    stats = store.stats(account_id=ACCOUNT)
    assert stats["bars_total"] == 3
    assert stats["fills_total"] == 6


def test_stats_summary(tmp_path):
    store_path = _seed_store(tmp_path)
    store = ingest.ResearchAccountStore(store_path)
    stats = store.stats()
    assert stats["accounts"] == [ACCOUNT]
    assert stats["bars_total"] == 3
    assert stats["bars_by_symbol"] == {"EURUSD": 2, "XAUUSD": 1}
    assert stats["fills_total"] == 6
    assert stats["strategies"] == [
        "dc-rsi-m5-eurusd",
        "kz-adx-m15-xauusd",
        "open-only-strat",
    ]


# ---------------------------------------------------------------------------
# malformed staged configs — loud, file + field named
# ---------------------------------------------------------------------------


def test_malformed_config_missing_section_names_file_and_field(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    path = tmp_path / "bad-bars.yaml"
    path.write_text(
        yaml.safe_dump({"schema": ingest.BARS_SCHEMA, "endpoint": "mock://x"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as ei:
        store.ingest_bars(ingest.load_staged_bars(path), path, account_id=ACCOUNT)
    msg = str(ei.value)
    assert "missing required field 'bars'" in msg
    assert "bad-bars.yaml" in msg


def test_malformed_config_non_mapping_document(tmp_path):
    path = tmp_path / "list-doc.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        ingest.load_staged_bars(path)
    msg = str(ei.value)
    assert "must parse to a mapping" in msg
    assert "list-doc.yaml" in msg


def test_malformed_config_wrong_schema(tmp_path):
    path = tmp_path / "wrong-schema.yaml"
    path.write_text(
        yaml.safe_dump({"schema": "nope_v1", "endpoint": "mock://x", "bars": []}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as ei:
        ingest.load_staged_bars(path)
    msg = str(ei.value)
    assert ingest.BARS_SCHEMA in msg
    assert "field 'schema'" in msg
    assert "wrong-schema.yaml" in msg


def test_malformed_bar_row_missing_ts(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = bars_doc()
    del doc["bars"][0]["ts"]
    with pytest.raises(ValueError) as ei:
        store.ingest_bars(doc, tmp_path / "bars.yaml", account_id=ACCOUNT)
    assert "missing required field 'ts'" in str(ei.value)


def test_malformed_fill_row_missing_fill_id(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = fills_doc()
    del doc["fills"][0]["fill_id"]
    with pytest.raises(ValueError) as ei:
        store.ingest_fills(doc, tmp_path / "fills.yaml", account_id=ACCOUNT)
    assert "missing required field 'fill_id'" in str(ei.value)


def test_malformed_fill_row_bad_side(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = fills_doc()
    doc["fills"][0]["side"] = "sideways"
    with pytest.raises(ValueError) as ei:
        store.ingest_fills(doc, tmp_path / "fills.yaml", account_id=ACCOUNT)
    assert "must be 'buy' or 'sell'" in str(ei.value)


def test_duplicate_bar_in_file_rejected(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = bars_doc()
    doc["bars"].append(dict(doc["bars"][0]))  # same account/symbol/tf/ts
    with pytest.raises(ValueError) as ei:
        store.ingest_bars(doc, tmp_path / "bars.yaml", account_id=ACCOUNT)
    assert "duplicate bar" in str(ei.value)


# ---------------------------------------------------------------------------
# mock-only re-scope — live/demo endpoints refused BEFORE any socket opens
# ---------------------------------------------------------------------------


@pytest.fixture()
def fail_closed_sockets(monkeypatch):
    """Any socket construction/connect attempt fails the test loudly."""

    def _no_socket(*args, **kwargs):
        raise AssertionError(
            "network attempted — mock-only re-scope forbids any socket"
        )

    monkeypatch.setattr(socket, "socket", _no_socket)
    monkeypatch.setattr(socket, "create_connection", _no_socket)


def test_live_endpoint_refused_before_any_socket(tmp_path, fail_closed_sockets):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = bars_doc()
    doc["endpoint"] = "wss://demo.ctraderapi.com/v2"
    with pytest.raises(ingest.MockOnlyRescopeError) as ei:
        store.ingest_bars(doc, tmp_path / "live.yaml", account_id=ACCOUNT)
    msg = str(ei.value)
    assert "MOCK-ONLY RE-SCOPE VIOLATION" in msg
    assert "wss://demo.ctraderapi.com/v2" in msg


def test_host_field_refused(tmp_path, fail_closed_sockets):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = bars_doc()
    doc["host"] = "demo.ctraderapi.com"
    with pytest.raises(ingest.MockOnlyRescopeError) as ei:
        store.ingest_bars(doc, tmp_path / "hosted.yaml", account_id=ACCOUNT)
    assert "MOCK-ONLY RE-SCOPE VIOLATION" in str(ei.value)
    assert "'host'" in str(ei.value)


def test_missing_endpoint_is_input_error_not_silent(tmp_path):
    store = ingest.ResearchAccountStore(tmp_path / "r.duckdb")
    doc = bars_doc()
    del doc["endpoint"]
    with pytest.raises(ValueError) as ei:
        store.ingest_bars(doc, tmp_path / "bars.yaml", account_id=ACCOUNT)
    msg = str(ei.value)
    assert "missing required field 'endpoint'" in msg
    assert "mock-only" in msg


def test_cli_live_endpoint_refusal_exit_code(tmp_path, capsys, fail_closed_sockets):
    doc = bars_doc()
    doc["endpoint"] = "https://live.ctraderapi.com"
    path = tmp_path / "live.json"
    path.write_text(json.dumps(doc), encoding="utf-8")  # real JSON payload path
    rc = ingest.main(
        [
            "--account-id",
            ACCOUNT,
            "--store",
            str(tmp_path / "r.duckdb"),
            "--bars",
            str(path),
        ]
    )
    assert rc == ingest.EXIT_MOCK_ONLY == 4
    assert "MOCK-ONLY RE-SCOPE REFUSAL" in capsys.readouterr().err


def test_staged_endpoint_accepted(tmp_path, fail_closed_sockets):
    """mock:// endpoints ingest fine under the fail-closed socket fence."""
    store_path = _seed_store(tmp_path)
    stats = ingest.ResearchAccountStore(store_path).stats()
    assert stats["bars_total"] == 3


# ---------------------------------------------------------------------------
# per-strategy report — rows match hand-computed seeds
# ---------------------------------------------------------------------------


def test_report_rows_match_seed(tmp_path):
    store_path = _seed_store(tmp_path)
    doc = report.build_report(store_path)
    assert doc["schema"] == report.REPORT_SCHEMA
    assert doc["zero_state"] is False
    rows = {s["strategy_id"]: s for s in doc["strategies"]}

    # dc-rsi-m5-eurusd: pnl [+100, -40, +60] -> 3 trades, 120.0 pnl,
    # 2/3 win rate, equity [100, 60, 120] -> max dd 40.0
    s1 = rows["dc-rsi-m5-eurusd"]
    assert s1["trade_count"] == 3
    assert s1["decided_trades"] == 3
    assert s1["pnl"] == pytest.approx(120.0)
    assert s1["win_rate"] == pytest.approx(2 / 3)
    assert s1["max_drawdown"] == pytest.approx(40.0)

    # kz-adx-m15-xauusd: pnl [-25, +35] -> 2 trades, 10.0 pnl, 1/2 win rate,
    # equity [-25, 10] -> max dd 25.0
    s2 = rows["kz-adx-m15-xauusd"]
    assert s2["trade_count"] == 2
    assert s2["pnl"] == pytest.approx(10.0)
    assert s2["win_rate"] == pytest.approx(0.5)
    assert s2["max_drawdown"] == pytest.approx(25.0)

    # open-only-strat: one open fill, no realized pnl -> zero-value row,
    # single-row equity series -> max dd 0.0
    s3 = rows["open-only-strat"]
    assert s3["trade_count"] == 1
    assert s3["decided_trades"] == 0
    assert s3["pnl"] == 0.0
    assert s3["win_rate"] == 0.0
    assert s3["max_drawdown"] == 0.0


def test_report_markdown_and_json_outputs(tmp_path):
    store_path = _seed_store(tmp_path)
    md_path = tmp_path / "out" / "report.md"
    json_path = tmp_path / "out" / "report.json"
    rc = report.main(
        [
            "--store",
            str(store_path),
            "--out",
            str(md_path),
            "--json",
            str(json_path),
        ]
    )
    assert rc == 0
    md = md_path.read_text(encoding="utf-8")
    assert "# Research observation report" in md
    assert "| dc-rsi-m5-eurusd | 3 | 3 | 120.00 | 66.7% | 40.00 |" in md
    assert "| kz-adx-m15-xauusd | 2 | 2 | 10.00 | 50.0% | 25.00 |" in md
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert doc["bars_total"] == 3
    assert doc["fills_total"] == 6
    assert len(doc["strategies"]) == 3


def test_report_account_filter(tmp_path):
    store_path = _seed_store(tmp_path)
    doc = report.build_report(store_path, account_id=ACCOUNT)
    assert doc["account_filter"] == ACCOUNT
    assert len(doc["strategies"]) == 3
    other = report.build_report(store_path, account_id="some-other-account")
    assert other["zero_state"] is True
    assert other["strategies"] == []


# ---------------------------------------------------------------------------
# empty store — first-class zero state, exit 0
# ---------------------------------------------------------------------------


def test_empty_store_zero_state_exit0(tmp_path, capsys):
    db = tmp_path / "empty.duckdb"
    rc = report.main(["--store", str(db)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "zero-state" in out.lower()
    assert "No strategies with fills" in out
    doc = report.build_report(db)
    assert doc["zero_state"] is True
    assert doc["strategies"] == []
    assert doc["bars_total"] == 0


def test_empty_store_json_zero_state(tmp_path):
    db = tmp_path / "empty.duckdb"
    json_path = tmp_path / "empty.json"
    rc = report.main(["--store", str(db), "--json", str(json_path)])
    assert rc == 0
    doc = json.loads(json_path.read_text(encoding="utf-8"))
    assert doc["zero_state"] is True
    assert doc["strategies"] == []


# ---------------------------------------------------------------------------
# max-drawdown edges + CLI account-id requirement
# ---------------------------------------------------------------------------


def test_max_drawdown_edges():
    assert report.max_drawdown([]) == 0.0
    assert report.max_drawdown([5.0]) == 0.0
    assert report.max_drawdown([100.0, -40.0, 60.0]) == pytest.approx(40.0)
    assert report.max_drawdown([-10.0, 30.0]) == pytest.approx(10.0)


def test_cli_account_id_required_no_default(tmp_path):
    bars_path = _write_yaml(tmp_path, "bars.yaml", bars_doc())
    with pytest.raises(SystemExit) as ei:
        ingest.main(
            ["--store", str(tmp_path / "r.duckdb"), "--bars", str(bars_path)]
        )
    assert ei.value.code == 2


def test_cli_happy_path(tmp_path, capsys):
    bars_path = _write_yaml(tmp_path, "bars.yaml", bars_doc())
    fills_path = _write_yaml(tmp_path, "fills.yaml", fills_doc())
    rc = ingest.main(
        [
            "--account-id",
            ACCOUNT,
            "--store",
            str(tmp_path / "nested" / "r.duckdb"),
            "--bars",
            str(bars_path),
            "--fills",
            str(fills_path),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "research ingest ok" in out
    assert f"account={ACCOUNT}" in out
    assert "bars=3" in out
    assert "fills=6" in out
