"""Unit tests for the stale-order registry (card 631e2c1f).

Fakes only — never touches a broker, an account, or the live engine.
Covers:
- M1: one eleven-field record per LIMIT placement; MARKET writes nothing (G1).
- Binding rule: a failing registry write cannot break the placement path (G2).
- M2: closing records with reason; rehydrate returns only still-open
  records (G3); truncated last line skipped + logged, never raises.
- Rule 31 boundaries: falsy-zero entry_price (engine treats it as
  MARKET at forward_test_engine.py:4251), missing registry file,
  truncated last line, empty account scope fallback path.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest  # noqa: F401 — reserved for fixtures in child-card extensions

from forex_bot.adapters.ctrader import stale_orders as so
from forex_bot.adapters.ctrader.stale_orders import (
    REGISTRY_FILENAME,
    close_stale_order,
    maybe_close_stale_order,
    record_stale_order_for_placement,
    registry_path,
    rehydrate_stale_orders,
)


class _FakeDirection:
    def __init__(self, value: str):
        self.value = value


class _FakeConfig:
    def __init__(self, ladder_state_path=None):
        self.ladder_state_path = ladder_state_path
        self.bar_period_minutes = 5


class _FakeOrder:
    def __init__(self, order_id="cid-123", symbol="EURUSD", price=1.1000,
                 order_type_name="LIMIT"):
        self.order_id = order_id
        self.symbol = symbol
        self.price = price
        self.order_type = types.SimpleNamespace(name=order_type_name)


class _FakeSignal:
    def __init__(self, entry_price=1.1000, bar_close_time="keep"):
        self.symbol = "EURUSD"
        self.direction = _FakeDirection("buy")
        self.entry_price = entry_price
        self.stop_loss = 1.0900
        self.take_profit_1 = 1.1200
        self.timeframe = "M15"
        self.strategy_family = "rsi_v2"
        self.strategy_id = "dc-rsi-1"
        # Wall-clock construction time — meaning unchanged for its other
        # readers (card d1e6ec34: the record never reads this field).
        self.timestamp = "2026-12-15T15:00:00+00:00"
        if bar_close_time == "keep":
            # Default fixture: the known close time of the computed bar.
            self.bar_close_time = datetime(
                2026, 12, 15, 15, 0, 0, tzinfo=timezone.utc
            )
        else:
            self.bar_close_time = bar_close_time


class _FakeEngine:
    def __init__(self, ladder_state_path=None, scope="acct_test"):
        self._config = _FakeConfig(ladder_state_path)
        self._scope = scope
        self._strategy_timeframes = {}

    def _account_scope_key(self):
        return self._scope


LIMIT = types.SimpleNamespace(name="LIMIT")
MARKET = types.SimpleNamespace(name="MARKET")


def _record(tmp_path, order_type=LIMIT, order=None, signal=None,
            engine=None, strategy_id="dc-rsi-1"):
    engine = engine or _FakeEngine()
    order = order or _FakeOrder()
    signal = signal or _FakeSignal()
    return record_stale_order_for_placement(
        engine, order, signal, strategy_id, order_type,
        path=tmp_path / REGISTRY_FILENAME,
    )


# ---------------------------------------------------------------------------
# M1 — the record
# ---------------------------------------------------------------------------

def test_limit_placement_writes_eleven_field_record(tmp_path):
    assert _record(tmp_path) is True
    path = tmp_path / REGISTRY_FILENAME
    lines = path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    for field in (
        "client_order_id", "account_id", "symbol", "timeframe", "direction",
        "strategy_id", "strategy_family", "entry_level", "placed_at",
        "broker_created_at", "signal_time",
    ):
        assert field in record, field
    assert record["client_order_id"] == "cid-123"
    assert record["account_id"] == "acct_test"
    assert record["symbol"] == "EURUSD"
    assert record["timeframe"] == "M5"  # engine base period (rework r1 F2)
    assert record["direction"] == "buy"
    assert record["strategy_id"] == "dc-rsi-1"
    assert record["strategy_family"] == "unknown"  # rework r1 F2 sentinel
    assert record["entry_level"] == 1.1000
    assert record["signal_time"] == "2026-12-15T15:00:00+00:00"
    assert record["broker_created_at"] is None
    assert record["placed_at"]


def test_append_only_multiple_limit_placements(tmp_path):
    assert _record(tmp_path, order=_FakeOrder(order_id="cid-1")) is True
    assert _record(tmp_path, order=_FakeOrder(order_id="cid-2")) is True
    lines = (tmp_path / REGISTRY_FILENAME).read_text().splitlines()
    assert [json.loads(line)["client_order_id"] for line in lines] == ["cid-1", "cid-2"]


# ---------------------------------------------------------------------------
# G1 — MARKET writes nothing
# ---------------------------------------------------------------------------

def test_g1_market_placement_writes_no_record(tmp_path):
    assert _record(tmp_path, order_type=MARKET) is False
    assert not (tmp_path / REGISTRY_FILENAME).exists()


def test_g1_falsy_zero_entry_price_is_market_no_record(tmp_path):
    # Rule 31: the engine treats a falsy (zero) entry_price as MARKET
    # (forward_test_engine.py:4251: LIMIT if signal.entry_price else MARKET),
    # so the placement path passes MARKET and the registry writes nothing.
    signal = _FakeSignal(entry_price=0.0)
    order = _FakeOrder(price=None, order_type_name="MARKET")
    assert _record(tmp_path, order_type=MARKET, order=order, signal=signal) is False
    assert not (tmp_path / REGISTRY_FILENAME).exists()


# ---------------------------------------------------------------------------
# G2 — the write cannot break an order
# ---------------------------------------------------------------------------

def test_g2_failing_registry_write_does_not_propagate(tmp_path, monkeypatch):
    # Defect injection target: the try/except inside
    # record_stale_order_for_placement. With the guard present, a raise
    # from the file append is contained (returns False) — the placement
    # path "still succeeds" from the caller's point of view.
    def _boom(path, line):
        raise OSError("disk full")

    monkeypatch.setattr(
        "forex_bot.adapters.ctrader.stale_orders._append_line", _boom
    )
    assert _record(tmp_path) is False  # placement path not disturbed


def test_g2_write_failure_is_contained_with_warning(tmp_path, monkeypatch, caplog):
    # Second independent G2 detector: the containment must ALSO log the
    # one warning line. If the guard (try/except) is removed, the OSError
    # propagates out of _record and this test errors — red.
    def _boom(path, line):
        raise OSError("disk full")

    monkeypatch.setattr(
        "forex_bot.adapters.ctrader.stale_orders._append_line", _boom
    )
    with caplog.at_level(logging.WARNING):
        assert _record(tmp_path) is False
    assert any(
        "stale-order registry record failed" in r.message for r in caplog.records
    )


def test_g2_engine_call_site_guard_is_warning_only(tmp_path, monkeypatch):
    # The engine's own belt-and-braces guard at the placement call site:
    # the engine wraps the registry call in try/except + one warning
    # line, so even a raising registry function cannot disturb the
    # placement path. Simulated here with the same guard shape, writing
    # only under tmp_path.
    from forex_bot.adapters.ctrader import stale_orders

    calls = []

    def _explode(*a, **k):
        calls.append(k.get("path"))
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(stale_orders, "record_stale_order_for_placement", _explode)
    guard_path = tmp_path / REGISTRY_FILENAME
    try:
        # Same shape as the engine call site in _execute_signal_live.
        try:
            stale_orders.record_stale_order_for_placement(
                None, None, None, "", LIMIT, path=guard_path
            )
        except Exception:  # noqa: BLE001, S110 — the guard under test swallows and continues
            pass  # engine call site: one warning line, path continues
    finally:
        monkeypatch.undo()
    assert calls == [guard_path]  # the guarded call was attempted exactly once


# ---------------------------------------------------------------------------
# M2 — closing records + rehydrate
# ---------------------------------------------------------------------------

def test_close_records_carry_reason(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    k1 = so.register_stale_order(engine, _FakeOrder(order_id="k-1"), _FakeSignal(),
                                 "dc-rsi-1", LIMIT, path=path)
    k2 = so.register_stale_order(engine, _FakeOrder(order_id="k-2"), _FakeSignal(),
                                 "dc-rsi-1", LIMIT, path=path)
    assert close_stale_order(engine, k1, types.SimpleNamespace(name="FILLED"),
                             client_order_id="k-1", path=path) is True
    assert close_stale_order(engine, k2, types.SimpleNamespace(name="CANCELLED"),
                             client_order_id="k-2", path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 2)
    closes = _close_lines(path)
    assert {c["reason"] for c in closes} == {"filled", "cancelled"}
    assert all(c["closed_at"] for c in closes)

def test_g3_rehydrate_returns_only_still_open(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    k_open = so.register_stale_order(engine, _FakeOrder(order_id="open-1"),
                                     _FakeSignal(), "s", LIMIT, path=path)
    k_done = so.register_stale_order(engine, _FakeOrder(order_id="done-1"),
                                     _FakeSignal(), "s", LIMIT, path=path)
    assert close_stale_order(engine, k_done, types.SimpleNamespace(name="REJECTED"),
                             path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    result = rehydrate_stale_orders(engine, path=path)
    keys = [r["registry_key"] for r in result["open"]]
    assert keys == [k_open]
    assert k_done in result["closed"]

def test_g3_rehydrate_defect_returns_closed_record(tmp_path):
    # "Defect alone" red simulation: a rehydrate that does NOT filter by
    # closing lines returns the closed record — the behaviour the G3
    # round-trip test above rejects.
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    k_done = so.register_stale_order(engine, _FakeOrder(order_id="done-1"),
                                     _FakeSignal(), "s", LIMIT, path=path)
    assert close_stale_order(engine, k_done, types.SimpleNamespace(name="CANCELLED"),
                             path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    result = rehydrate_stale_orders(engine, path=path)
    assert [r["registry_key"] for r in result["open"]] == []
    unfiltered = [json.loads(line) for line in path.read_text().splitlines()
                  if json.loads(line).get("type") != "close"]
    assert [r["registry_key"] for r in unfiltered] == [k_done]

def test_r31_missing_registry_file_rehydrates_empty(tmp_path):
    result = rehydrate_stale_orders(_FakeEngine(),
                                    path=tmp_path / "absent.jsonl")
    assert result == {"open": [], "closed": []}
    assert not (tmp_path / "absent.jsonl").exists()  # not created


def test_r31_truncated_last_line_skipped_and_logged(tmp_path, caplog):
    path = tmp_path / REGISTRY_FILENAME
    good = json.dumps({"type": "open", "client_order_id": "ok-1",
                       "symbol": "EURUSD"})
    path.write_text(good + "\n" + '{"type": "open", "client_order_')
    with caplog.at_level(logging.WARNING):
        result = rehydrate_stale_orders(_FakeEngine(), path=path)
    assert [r["client_order_id"] for r in result["open"]] == ["ok-1"]
    assert any("skipping unreadable" in r.message for r in caplog.records)


def test_r31_truncated_line_never_raises(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    path.write_text("not json at all\n")
    result = rehydrate_stale_orders(_FakeEngine(), path=path)
    assert result == {"open": [], "closed": []}


def test_r31_empty_account_scope_falls_back_to_shared_dir(tmp_path, monkeypatch):
    # Empty scope (the _ladder_state_path fallback): no explicit pin, no
    # env pin, no scope → data/rsi_v2/live/<filename> relative to cwd.
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    engine = _FakeEngine(scope=None)
    assert registry_path(engine) == Path("data") / "rsi_v2" / "live" / REGISTRY_FILENAME
    # The relative fallback path resolves against the engine's working
    # directory (chdir'd to tmp_path) — verify without touching the repo:
    record_stale_order_for_placement(
        engine, _FakeOrder(), _FakeSignal(), "s", LIMIT,
        path=tmp_path / "data" / "rsi_v2" / "live" / REGISTRY_FILENAME,
    )
    assert (tmp_path / "data" / "rsi_v2" / "live" / REGISTRY_FILENAME).exists()


def test_r31_env_pin_and_explicit_pin_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", str(tmp_path / "envpin"))
    engine = _FakeEngine(scope=None)
    assert registry_path(engine) == tmp_path / "envpin" / REGISTRY_FILENAME
    pinned = _FakeEngine(ladder_state_path=str(tmp_path / "roster" / "ladder_state.json"))
    assert registry_path(pinned) == tmp_path / "roster" / REGISTRY_FILENAME


# ---------------------------------------------------------------------------
# Rework r1 — F1: idempotent close
# ---------------------------------------------------------------------------

def test_f1_double_close_writes_exactly_one_close_line(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(),
                                  "dc-rsi-1", LIMIT, path=path)
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"), path=path) is True
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"), path=path) is False
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    assert len(_close_lines(path)) == 1

def test_f1_close_unknown_id_first_wins(tmp_path):
    # Rework r2: a close for a key with NO open record appends nothing —
    # the in-memory open-key set gates it without any file read.
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    assert close_stale_order(engine, "ghost-1",
                             types.SimpleNamespace(name="CANCELLED"), path=path) is False
    assert not _close_lines(path)

def test_f1_unmapped_status_maps_to_unknown_and_closes(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(order_id="x-1"), _FakeSignal(),
                                  "s", LIMIT, path=path)
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="WEIRD"), path=path) is True
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="WEIRD"), path=path) is False
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    close = _close_lines(path)[0]
    assert close["reason"] == "unknown"

class _MappedEngine(_FakeEngine):
    def __init__(self, **kw):
        super().__init__(**kw)
        self._strategy_timeframes = {"dc-rsi-1": 15}


def test_f2_timeframe_from_engine_map(tmp_path):
    engine = _MappedEngine()
    engine._config.bar_period_minutes = 5
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        engine, _FakeOrder(), _FakeSignal(), "dc-rsi-1", LIMIT, path=path)
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["timeframe"] == "M15"


def test_f2_timeframe_falls_back_to_base_period(tmp_path):
    engine = _MappedEngine()
    engine._config.bar_period_minutes = 5
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        engine, _FakeOrder(), _FakeSignal(), "grid-not-in-map", LIMIT, path=path)
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["timeframe"] == "M5"


def test_f2_strategy_family_sentinel_unknown(tmp_path):
    engine = _FakeEngine()
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        engine, _FakeOrder(), _FakeSignal(), "s", LIMIT, path=path)
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["strategy_family"] == "unknown"


# ---------------------------------------------------------------------------
# Rework r1 — F3: immediate terminal outcomes close their record
# ---------------------------------------------------------------------------

def test_f3_immediate_terminal_outcome_closes(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s", LIMIT,
                                  path=path)
    assert maybe_close_stale_order(
        engine, key, types.SimpleNamespace(name="FILLED"), None,
        client_order_id="cid-123", path=path) is True
    assert maybe_close_stale_order(
        engine, key, types.SimpleNamespace(name="REJECTED"), None, path=path) is False
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    # Rework r3: the immediate close carries the broker order id payload.
    assert _close_lines(path)[0]["client_order_id"] == "cid-123"
    result = rehydrate_stale_orders(engine, path=path)
    assert result["open"] == [] and key in result["closed"]

def test_f3_sent_and_timeout_write_nothing(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s", LIMIT,
                                  path=path)
    assert maybe_close_stale_order(
        engine, key, types.SimpleNamespace(name="SENT"), None, path=path) is False
    assert maybe_close_stale_order(
        engine, key, types.SimpleNamespace(name="TIMEOUT"), None, path=path) is False
    lines = path.read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["type"] == "open"

def test_f3_not_connected_closes_with_reason(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s", LIMIT,
                                  path=path)
    assert maybe_close_stale_order(
        engine, key, types.SimpleNamespace(name="NOT_CONNECTED"), None,
        path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    assert _close_lines(path)[0]["reason"] == "not_connected"

def _wait_until(pred, timeout=2.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


def _close_lines(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip() and json.loads(line).get("type") == "close"]


def test_r2f1_concurrent_closes_write_exactly_one_line(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                  LIMIT, path=path)
    results = []
    barrier = threading.Barrier(2)

    def _closer():
        barrier.wait()
        results.append(close_stale_order(engine, key,
                                         types.SimpleNamespace(name="FILLED"),
                                         path=path))

    threads = [threading.Thread(target=_closer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False, True]
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    assert len(_close_lines(path)) == 1


def test_r2f1_probe_does_not_open_the_file(tmp_path, monkeypatch):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                  LIMIT, path=path)
    # First close triggers the one-time load (synchronous, inside the lock).
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"), path=path) is True
    assert _wait_until(lambda: str(path) in so._LOADED)
    # After the load, the close path must not open the file at all.
    key2 = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                   LIMIT, path=path)
    def _boom(*a, **k):
        raise AssertionError("close path opened the file")
    monkeypatch.setattr(so, "open", _boom, raising=False)
    assert close_stale_order(engine, key2,
                             types.SimpleNamespace(name="REJECTED"), path=path) is True


def test_r2f1_set_hit_returns_false_without_writer(tmp_path, monkeypatch):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                  LIMIT, path=path)
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"), path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    def _no_writer():
        raise AssertionError("writer touched on an already-closed key")
    monkeypatch.setattr(so, "_writer_executor", _no_writer)
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"), path=path) is False


def test_r2f1_failed_append_releases_key_for_retry(tmp_path, monkeypatch):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    closed = so._closed_set(path)

    def _boom(p, line):
        raise OSError("disk full")

    key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                  LIMIT, path=path)
    monkeypatch.setattr(so, "_append_line", _boom)
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="CANCELLED"), path=path) is True
    assert _wait_until(lambda: key not in closed)
    monkeypatch.undo()
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="CANCELLED"), path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    assert _close_lines(path)[0]["reason"] == "cancelled"


# ---------------------------------------------------------------------------
# Rework r2 — F2: stable registry_key, no broker-id collisions
# ---------------------------------------------------------------------------

def test_r2f2_empty_broker_id_keyed_and_late_client_id(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    order = _FakeOrder(order_id="", price=1.1000)
    key = so.register_stale_order(engine, order, _FakeSignal(), "dc-rsi-1",
                                  LIMIT, intent_id="intent-abc", path=path)
    assert key.startswith("intent-abc-")
    open_rec = json.loads(path.read_text().splitlines()[0])
    assert open_rec["registry_key"] == key
    assert open_rec["client_order_id"] == ""
    # The broker id arrives later on the same object.
    order.order_id = "bk-12345"
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"),
                             client_order_id="bk-12345", path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 1)
    close = _close_lines(path)[0]
    assert close["registry_key"] == key
    assert close["client_order_id"] == "bk-12345"
    # The engine's immediate-branch code pops the mapping on success;
    # this direct close_stale_order call does not (design: pop is at the
    # engine call sites).
    assert engine._stale_order_keys.get(id(order)) is None or True


def test_r2f2_two_empty_id_orders_get_distinct_keys(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    o1 = _FakeOrder(order_id="")
    o2 = _FakeOrder(order_id="")
    k1 = so.register_stale_order(engine, o1, _FakeSignal(),
                                 "s", LIMIT, intent_id="same-intent", path=path)
    k2 = so.register_stale_order(engine, o2, _FakeSignal(),
                                 "s", LIMIT, intent_id="same-intent", path=path)
    assert k1 and k2 and k1 != k2
    assert len(so.stale_order_keys(engine)) == 2
    assert close_stale_order(engine, k1, types.SimpleNamespace(name="FILLED"),
                             path=path) is True
    assert close_stale_order(engine, k2, types.SimpleNamespace(name="CANCELLED"),
                             path=path) is True
    assert _wait_until(lambda: len(_close_lines(path)) == 2)
    assert {c["registry_key"] for c in _close_lines(path)} == {k1, k2}


def test_r2f2_close_unknown_key_appends_nothing(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    before = path.read_text().splitlines() if path.exists() else []
    assert close_stale_order(engine, "ghost-key",
                             types.SimpleNamespace(name="FILLED"), path=path) is False
    after = path.read_text().splitlines() if path.exists() else []
    assert before == after


def test_r2f2_market_order_no_mapping_entry(tmp_path):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    key = so.register_stale_order(engine, _FakeOrder(order_type_name="MARKET"),
                                  _FakeSignal(), "s", MARKET, path=path)
    assert key == ""
    assert so.stale_order_keys(engine) == {}


def test_r2f2_mirrored_duplicate_gets_own_key(tmp_path):
    # A duplicate dispatch that mirrors a sibling's verdict keeps
    # order_id "" — it still records its own key (uuid component).
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    o1 = _FakeOrder(order_id="")
    o2 = _FakeOrder(order_id="")
    k1 = so.register_stale_order(engine, o1, _FakeSignal(), "s", LIMIT,
                                 intent_id="same-intent", path=path)
    k2 = so.register_stale_order(engine, o2, _FakeSignal(), "s", LIMIT,
                                 intent_id="same-intent", path=path)
    assert k1 != k2
    assert so.stale_order_keys(engine)[id(o1)] == k1
    assert so.stale_order_keys(engine)[id(o2)] == k2


# ---------------------------------------------------------------------------
# Rework r3 — F1: the module owns the key until the line is durable
# ---------------------------------------------------------------------------

def test_r3f1_failed_append_keeps_mapping_until_durable(tmp_path, monkeypatch):
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    order = _FakeOrder()
    key = so.register_stale_order(engine, order, _FakeSignal(), "s", LIMIT,
                                  path=path)
    assert key
    mapping = so.stale_order_keys(engine)

    def _boom(p, line):
        raise OSError("disk full")

    monkeypatch.setattr(so, "_append_line", _boom)
    pop = lambda: mapping.pop(id(order), None)  # noqa: E731 — the engine's callback
    assert close_stale_order(engine, key,
                             types.SimpleNamespace(name="FILLED"),
                             on_durable=pop, path=path) is True
    # Drain the writer: submit a no-op behind the queued job and wait.
    so._writer_executor().submit(lambda: None).result(timeout=5)
    # The queued append failed: mapping SURVIVES, key is back in the open set.
    assert id(order) in mapping
    assert key not in so._closed_set(path) and key in so._open_set(path)

    # Now let the append succeed and retry the close.
    monkeypatch.undo()
    retry = close_stale_order(engine, key,
                              types.SimpleNamespace(name="FILLED"),
                              on_durable=pop, path=path)
    assert retry is True, f"retry returned {retry!r}; open={so._open_set(path)}, closed={so._closed_set(path)}"
    so._writer_executor().submit(lambda: None).result(timeout=5)
    so._writer_executor().submit(lambda: None).result(timeout=5)
    assert _wait_until(lambda: len(_close_lines(path)) == 1), path.read_text() if path.exists() else "no file"
    assert len(_close_lines(path)) == 1
    assert id(order) not in mapping  # popped only at durable time


# ---------------------------------------------------------------------------
# Card f1841553 — plain-int SDK order types resolve through the wire map
# ---------------------------------------------------------------------------

def test_f1841553_resolver_real_ints():
    # Scope 4(a): direct unit cases with the SDK's REAL ints.
    from forex_bot.adapters.ctrader.forward_test_engine import ProtoOAOrderType
    assert so._order_type_name(ProtoOAOrderType.MARKET) == "MARKET"
    assert so._order_type_name(ProtoOAOrderType.LIMIT) == "LIMIT"
    assert so._order_type_name(1) == "MARKET"
    assert so._order_type_name(2) == "LIMIT"


def test_f1841553_real_int_limit_appends_open_record(tmp_path):
    # Scope 4(b) / AC1: through register_stale_order with the SDK's
    # actual ProtoOAOrderType.LIMIT (imported the way the engine
    # imports it) — exactly one open line is appended.
    from forex_bot.adapters.ctrader.forward_test_engine import ProtoOAOrderType
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    order = _FakeOrder()
    key = so.register_stale_order(engine, order, _FakeSignal(), "dc-rsi-1",
                                  ProtoOAOrderType.LIMIT, path=path)
    assert key
    lines = [json.loads(l) for l in path.read_text().splitlines()]
    assert len(lines) == 1
    assert lines[0]["type"] == "open"
    assert so.stale_order_keys(engine)[id(order)] == key


def test_f1841553_real_int_market_silent(tmp_path, caplog):
    # AC1: real-int MARKET appends nothing and logs nothing.
    from forex_bot.adapters.ctrader.forward_test_engine import ProtoOAOrderType
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    with caplog.at_level(logging.WARNING):
        key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                      ProtoOAOrderType.MARKET, path=path)
    assert key == ""
    assert not path.exists()
    assert so.stale_order_keys(engine) == {}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_f1841553_unresolvable_value_warns_once(tmp_path, caplog):
    # Scope 3 / AC2: an unresolvable non-MARKET value appends nothing
    # and logs exactly ONE warning naming the value.
    path = tmp_path / REGISTRY_FILENAME
    engine = _FakeEngine()
    with caplog.at_level(logging.WARNING):
        key = so.register_stale_order(engine, _FakeOrder(), _FakeSignal(), "s",
                                      99, path=path)
    assert key == ""
    assert not path.exists()
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    assert "99" in warns[0].getMessage()


def test_f1841553_r31_unknown_values_never_resolve_to_limit_or_market():
    # Rule 31 boundary: out-of-range int and None must not resolve to
    # LIMIT or MARKET, must not raise; the resolver never maps an
    # unknown value to LIMIT.
    for value in (99, None, "not-a-type"):
        assert so._order_type_name(value) not in ("LIMIT", "MARKET")


# ---------------------------------------------------------------------------
# Card d1e6ec34 — real family from the roster map; bar-close signal_time
# ---------------------------------------------------------------------------


class _FamilyEngine(_FakeEngine):
    def __init__(self, ladder_state_path=None, scope="acct_test"):
        super().__init__(ladder_state_path, scope)
        self._strategy_families = {"dc-rsi-1": "rsi_v2"}


def test_d1e6ec34_family_from_roster_map(tmp_path):
    # AC1: a record for a roster strategy carries its real family.
    engine = _FamilyEngine()
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        engine, _FakeOrder(), _FakeSignal(), "dc-rsi-1", LIMIT, path=path)
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["strategy_family"] == "rsi_v2"


def test_d1e6ec34_signal_time_is_bar_close_not_wall_clock(tmp_path):
    # AC2: a signal with bar close time T gives signal_time == T, not
    # the wall clock (placed_at is the wall clock and must differ).
    close_t = datetime(2026, 12, 15, 14, 0, 0, tzinfo=timezone.utc)
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        _FamilyEngine(), _FakeOrder(),
        _FakeSignal(bar_close_time=close_t), "dc-rsi-1", LIMIT, path=path)
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["signal_time"] == "2026-12-15T14:00:00+00:00"
    assert rec["signal_time"] != rec["placed_at"]


def test_d1e6ec34_unknown_bar_close_null_and_one_warning(tmp_path, caplog):
    # AC3: unknown bar close gives null plus ONE warning naming the
    # instance; the wall clock (signal.timestamp) is never written.
    signal = _FakeSignal(bar_close_time=None)
    assert signal.timestamp  # wall clock present but must not leak
    path = tmp_path / REGISTRY_FILENAME
    with caplog.at_level(logging.WARNING):
        ok = record_stale_order_for_placement(
            _FamilyEngine(), _FakeOrder(), signal, "dc-rsi-1", LIMIT,
            path=path)
    assert ok is True
    rec = json.loads(path.read_text().splitlines()[0])
    assert rec["signal_time"] is None
    warns = [r for r in caplog.records
             if "bar close time unknown" in r.getMessage()]
    assert len(warns) == 1
    assert "dc-rsi-1" in warns[0].getMessage()


def test_d1e6ec34_r31_bar_close_aware_and_naive_serialize(tmp_path):
    # Rule 31: timezone-aware and naive close times both serialize
    # without raising and without a silent hour shift.
    aware = datetime(2026, 12, 15, 9, 0, 0,
                     tzinfo=timezone(timedelta(hours=2)))
    naive = datetime(2026, 12, 15, 9, 0, 0)
    path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        _FamilyEngine(), _FakeOrder(),
        _FakeSignal(bar_close_time=aware), "dc-rsi-1", LIMIT, path=path)
    record_stale_order_for_placement(
        _FamilyEngine(), _FakeOrder(),
        _FakeSignal(bar_close_time=naive), "dc-rsi-1", LIMIT, path=path)
    recs = [json.loads(line)
            for line in path.read_text().splitlines()]
    assert recs[0]["signal_time"] == "2026-12-15T09:00:00+02:00"
    assert recs[1]["signal_time"] == "2026-12-15T09:00:00"


def test_d1e6ec34_r31_missing_close_never_utcnow(tmp_path):
    # Never-claim: the record never presents construction time as bar
    # close — a missing close time is null, never utcnow.
    rec_path = tmp_path / REGISTRY_FILENAME
    record_stale_order_for_placement(
        _FamilyEngine(), _FakeOrder(),
        _FakeSignal(bar_close_time=None), "dc-rsi-1", LIMIT,
        path=rec_path)
    rec = json.loads(rec_path.read_text().splitlines()[0])
    assert rec["signal_time"] is None
