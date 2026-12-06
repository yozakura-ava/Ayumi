"""Tests for the local deal store (card 95fb2ff9).

Fixtures are synthetic recorded-shape JSONL written to tmp_path (mirrors the
real export row shape from data/exports/backfill/*.jsonl). No broker calls.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

REPO = os.path.abspath(os.path.join(__file__, "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "src", "forex_bot"))
sys.path.insert(0, os.path.join(REPO, "src"))

from forex_bot.adapters.ctrader.deal_store import (  # noqa: E402
    UNLINKED,
    DealStore,
    position_net,
    resolve_symbol,
)


def deal(did, pid, sid=4, created=1796000000000, cpd=None, **kw):
    d = {
        "deal_id": did, "order_id": did + 1000, "position_id": pid,
        "volume": 100, "filled_volume": 100, "symbol_id": sid,
        "created_ms": created, "executed_ms": created + 300,
        "execution_price": 150.0, "trade_side": "BUY", "deal_status": "FILLED",
        "commission": -10,
    }
    if cpd is not None:
        d["close_position_detail"] = cpd
    d.update(kw)
    return d


CLOSE = {"entry_price": 149.0, "gross_profit": 5000, "swap": -120, "commission": -10,
         "balance": 100000, "closed_volume": 10000000}


@pytest.fixture
def ledger(tmp_path):
    rows = [
        {"event": "fill", "position_id": "555", "cell_id": "live:strat-x [demo-roster]@USDJPY",
         "symbol": "USDJPY", "exit_reason": "open", "outcome_r": None},
        {"event": "close", "position_id": "555", "cell_id": "live:strat-x [demo-roster]@USDJPY",
         "symbol": "USDJPY", "exit_reason": "tp", "outcome_r": 1.4},
    ]
    p = tmp_path / "ledger.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(p)


@pytest.fixture
def store(tmp_path, ledger):
    return DealStore(str(tmp_path / "deals"), ledger_path=ledger)


def test_append_and_idempotent_double_ingest(store):
    n1 = store.append_deals(46877902, [deal(1, 555), deal(2, 555, cpd=CLOSE)])
    assert n1 == 2
    n2 = store.append_deals(46877902, [deal(1, 555), deal(2, 555, cpd=CLOSE)])
    assert n2 == 0  # upsert by deal_id: re-pulls never duplicate
    rows = list(store.load_deals(46877902).values())
    assert len(rows) == 2
    assert rows[0]["schema_version"] == 1


def test_link_and_unlinked_kept(store):
    store.append_deals(46877902, [deal(1, 555, cpd=CLOSE), deal(2, 999, cpd=CLOSE)])
    pos = {p["position_id"]: p for p in store.positions(46877902)}
    assert pos["555"]["link_status"] == "linked"
    assert pos["555"]["strategy"] == "strat-x"
    assert pos["555"]["outcome_r"] == 1.4
    assert pos["999"]["link_status"] == UNLINKED  # kept, never dropped
    unlinked = store.positions(46877902, link_status=UNLINKED)
    assert [p["position_id"] for p in unlinked] == ["999"]


def test_position_net_includes_swap(store):
    store.append_deals(46877902, [deal(1, 555, cpd=CLOSE)])
    p = store.positions(46877902)[0]
    # (5000 + -10 + -120)/100 = 48.70; swap omission would have said 49.90
    assert p["net_usd"] == 48.70
    assert p["swap_usd"] == -1.20
    assert p["gross_usd"] == 50.00
    assert p["closed_volume_lots"] == 1.0


def test_symbol_resolution_ledger_wins_over_catalog():
    assert resolve_symbol({"symbol_id": 4}, "USDJPY") == "USDJPY"
    assert resolve_symbol({"symbol_id": 4}, None) == "USDJPY"   # catalog fallback
    assert resolve_symbol({"symbol_id": 4}, "unknown") == "USDJPY"
    assert resolve_symbol({"symbol_id": 4}, "SYMBOL_9") == "USDJPY"
    assert resolve_symbol({"symbol_id": 7}, None) == "unknown"  # unresolved stays loud


def test_watermark_resume(store):
    assert store.get_watermark(46877902) == 0
    store.append_deals(46877902, [deal(1, 555)])
    store.set_watermark(46877902, 1796000000300, 1)
    assert store.get_watermark(46877902) == 1796000000300
    # later watermark is durable across a fresh store instance
    store2 = DealStore(store.data_dir, ledger_path=store.ledger_path)
    assert store2.get_watermark(46877902) == 1796000000300


def test_group_report_by_symbol(store):
    store.append_deals(46877902, [deal(1, 555, cpd=CLOSE), deal(2, 999, sid=1, cpd=CLOSE)])
    rep = {r["group"]: r for r in store.group_report(46877902, group_by="symbol")}
    assert rep["USDJPY"]["net_usd"] == 48.70
    assert rep["USDJPY"]["unlinked"] == 0
    assert rep["EURUSD"]["unlinked"] == 1


def test_seed_import_and_empty_seed(tmp_path, store):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "export_deals_daily", os.path.join(REPO, "scripts", "ops", "export_deals_daily.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    f = tmp_path / "seed.jsonl"
    f.write_text("\n".join(json.dumps(deal(i, 555, cpd=CLOSE if i % 2 else None)) for i in (1, 2)) + "\n")
    assert len(mod.seed_file(str(f))) == 2
    bad = tmp_path / "empty.jsonl"
    bad.write_text('{"count": 0}\n')
    with pytest.raises(mod.PullError):
        mod.seed_file(str(bad))


def test_dry_run_seed_is_noop(tmp_path, store):
    # card a85d60eb: --dry-run --seed must not append rows or write the watermark
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "export_deals_daily", os.path.join(REPO, "scripts", "ops", "export_deals_daily.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    f = tmp_path / "seed.jsonl"
    f.write_text("\n".join(json.dumps(deal(i, 555, cpd=CLOSE)) for i in (1, 2)) + "\n")
    store.append_deals(46877902, [deal(999, 555)])
    store.set_watermark(46877902, 1796000000300, 1)
    data_dir = store.data_dir

    def snap():
        import hashlib
        h = hashlib.sha256()
        for name in sorted(os.listdir(data_dir)):
            p = os.path.join(data_dir, name)
            if os.path.isfile(p):
                h.update(name.encode())
                h.update(open(p, "rb").read())
        return h.hexdigest()

    before = snap()
    rc = mod.main(["--dry-run", "--seed", f"{f}:46877902", "--data-dir", data_dir])
    assert rc == 0
    after = snap()
    assert before == after  # byte-identical store: zero appends, zero watermark writes
    assert store.get_watermark(46877902) == 1796000000300
    assert len(store.load_deals(46877902)) == 1


def test_clipped_window_splits_then_fails_loud(tmp_path, monkeypatch):
    import importlib.util
    from datetime import datetime, timezone
    spec = importlib.util.spec_from_file_location(
        "export_deals_daily", os.path.join(REPO, "scripts", "ops", "export_deals_daily.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    calls = {"n": 0}

    def fake_pull(acct, a, b, tmp):
        calls["n"] += 1
        return [deal(calls["n"], 555)] if calls["n"] > 1 else None  # first call clipped

    monkeypatch.setattr(mod, "pull_window", fake_pull)
    a = datetime(2026, 12, 1, tzinfo=timezone.utc)
    b = datetime(2026, 12, 2, tzinfo=timezone.utc)
    rows = mod.window(46877902, a, b, str(tmp_path))
    assert len(rows) == 2  # halved window recovered the deals

    monkeypatch.setattr(mod, "pull_window", lambda *a_: None)  # always clipped
    with pytest.raises(mod.ClipError) as ei:
        mod.window(46877902, a, b, str(tmp_path))
    assert ei.value.exit_code == 4  # clip-at-depth is exit 4, not 3


def test_pull_error_vs_clip_exit_codes(tmp_path, monkeypatch):
    import importlib.util
    from datetime import datetime, timezone
    spec = importlib.util.spec_from_file_location(
        "export_deals_daily", os.path.join(REPO, "scripts", "ops", "export_deals_daily.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def boom(*a_):
        raise mod.PullFailure("exporter rc=1")

    monkeypatch.setattr(mod, "pull_window", boom)
    a = datetime(2026, 12, 1, tzinfo=timezone.utc)
    b = datetime(2026, 12, 2, tzinfo=timezone.utc)
    with pytest.raises(mod.PullFailure) as ei:
        mod.window(46877902, a, b, str(tmp_path))
    assert ei.value.exit_code == 3


def test_subprocess_timeout_classified_as_pull_failure(tmp_path, monkeypatch):
    import importlib.util
    from datetime import datetime, timezone
    spec = importlib.util.spec_from_file_location(
        "export_deals_daily", os.path.join(REPO, "scripts", "ops", "export_deals_daily.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def slow(acct, a, b, tmp):
        raise TimeoutError("120s elapsed")

    monkeypatch.setattr(mod, "_pull_window_inner", slow)
    with pytest.raises(mod.PullFailure, match="TimeoutError"):
        mod.pull_window(46877902, datetime(2026, 12, 1, tzinfo=timezone.utc),
                        datetime(2026, 12, 2, tzinfo=timezone.utc), str(tmp_path))


def test_since_filters_whole_positions_not_partial_money(tmp_path, ledger):
    store = DealStore(str(tmp_path / "deals"), ledger_path=ledger)
    t_open = 1796000000000 - 86_400_000  # opened a day BEFORE since
    store.append_deals(46877902, [deal(1, 555, created=t_open, cpd=CLOSE)])
    since = 1796000000000
    # no partial half-trade rows: position excluded entirely (first deal < since)
    assert store.positions(46877902, since_ms=since) == []
    assert len(store.positions(46877902)) == 1


def test_position_symbol_prefers_resolved_over_unknown(tmp_path):
    store = DealStore(str(tmp_path / "deals"), ledger_path=None)
    store.append_deals(46877902, [
        deal(1, 777, sid=99, created=1796000000000),              # unresolved -> unknown
        deal(2, 777, sid=4, created=1796000001000, cpd=CLOSE),    # closing deal resolves USDJPY
    ])
    p = store.positions(46877902)[0]
    assert p["symbol"] == "USDJPY"
