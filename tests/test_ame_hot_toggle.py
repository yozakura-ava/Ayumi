"""AME Slice B hot-toggle tests — strategy slots + watched-config apply.

Card 4a5adf0f (REQ AME-3). SESSION GATE: mock-only, zero network IO; every
write in this file lands under tmp_path (F0 class — never under repo data/).
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

import ame_config_watcher as acw
import ame_control_plane as acp
import ame_contract_fixture as fixture
import ame_engine as ame
import ame_market_hub as amh
import ame_session_layer as asl
import ame_slots as aslots

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)

MANIFEST_V1 = {
    "schema": "ame.slots/1",
    "slots": [
        {
            "slot_id": "eurusd-m5-alpha",
            "symbol": "EURUSD",
            "timeframe": 5,
            "strategy": "alpha-qualifier",
            "enabled": True,
            "warmup_bars": 2,
            "params": {"risk": 0.25},
        },
    ],
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _atomic_write_yaml(path, doc) -> None:
    """The operator drop protocol: sibling write + atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(yaml.safe_dump(doc, sort_keys=False))
    os.replace(tmp, path)


def _wait_until(fn, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001 — predicate errors are not-ready
            pass
        time.sleep(interval)
    return False


def _boot_engine(tmp_path, manifest_doc=None):
    watched = tmp_path / "watched" / "manifest.yaml"
    if manifest_doc is not None:
        _atomic_write_yaml(watched, manifest_doc)
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="paper", log_dir=tmp_path,
        poll_interval=0.05, heartbeat_interval=0.2,
        symbols=("EURUSD",), timeframes=(5,), watched_config=watched,
    )
    engine = ame.AMEEngine(cfg, session_layer=asl.MockSessionLayer())
    assert engine.boot() == ame.EXIT_OK
    return cfg, engine


def _feed_closed_bars(hub, symbol: str = "EURUSD", bars: int = 2,
                      start_offset: int = 0) -> None:
    """Ticks straddling 5m boundaries so bars actually close."""
    base = datetime(2026, 11, 3, 14, 4, 59, tzinfo=timezone.utc)
    base += timedelta(minutes=5 * start_offset)
    for i in range(bars):
        hub.ingest_tick(
            SimpleNamespace(symbol=symbol, bid=1.1 + i * 1e-4, ask=1.2 + i * 1e-4,
                            mid=1.15 + i * 1e-4, timestamp=base + timedelta(minutes=5 * i)),
            symbol,
        )
        hub.ingest_tick(
            SimpleNamespace(symbol=symbol, bid=1.1001 + i * 1e-4, ask=1.2001 + i * 1e-4,
                            mid=1.1501 + i * 1e-4,
                            timestamp=base + timedelta(minutes=5 * i, seconds=2)),
            symbol,
        )


# ---------------------------------------------------------------------------
# unit — slot lifecycle (warmup, isolation, enabled-only toggle)
# ---------------------------------------------------------------------------


def test_slot_warmup_activation_and_bar_isolation():
    table = aslots.SlotTable()
    result = table.apply_config(MANIFEST_V1)
    assert result["noop"] is False
    assert result["added"] == ["eurusd-m5-alpha"]
    slot = table.slots["eurusd-m5-alpha"]
    assert slot.state == aslots.WARMING_UP

    assert table.route_bar("GBPUSD:15", {}) == 0  # other symbol/TF: not for this slot
    assert slot.bars_seen == 0
    assert table.route_bar("EURUSD:5", {}) == 0   # warmup bar 1/2: forms, no evaluate
    assert table.route_bar("EURUSD:5", {}) == 1   # warmup bar 2/2: completes + evaluates
    assert slot.state == aslots.ACTIVE
    assert slot.bars_seen == 2
    assert slot.evaluations == 1


def test_enabled_only_toggle_preserves_slot_object_and_warmup():
    table = aslots.SlotTable()
    table.apply_config(MANIFEST_V1)
    slot = table.slots["eurusd-m5-alpha"]
    table.route_bar("EURUSD:5", {})
    table.route_bar("EURUSD:5", {})
    assert slot.state == aslots.ACTIVE and slot.bars_seen == 2

    disabled_doc = {
        "schema": "ame.slots/1",
        "slots": [{**MANIFEST_V1["slots"][0], "enabled": False}],
    }
    result = table.apply_config(disabled_doc)
    assert result.get("toggled") == ["eurusd-m5-alpha"]
    assert table.slots["eurusd-m5-alpha"] is slot, "enabled-only toggle must keep the object"
    assert slot.bars_seen == 2, "bar/warmup state must survive the toggle"
    assert slot.state == aslots.DISABLED

    result = table.apply_config(MANIFEST_V1)  # flip back on
    assert table.slots["eurusd-m5-alpha"] is slot
    assert slot.state == aslots.ACTIVE, "re-enable recomputes from preserved warmup"
    assert slot.bars_seen == 2


def test_params_change_recreates_slot_fresh():
    table = aslots.SlotTable()
    table.apply_config(MANIFEST_V1)
    slot = table.slots["eurusd-m5-alpha"]
    table.route_bar("EURUSD:5", {})
    changed = {
        "schema": "ame.slots/1",
        "slots": [{**MANIFEST_V1["slots"][0], "params": {"risk": 0.5}}],
    }
    result = table.apply_config(changed)
    assert result["changed"] == ["eurusd-m5-alpha"]
    fresh = table.slots["eurusd-m5-alpha"]
    assert fresh is not slot, "identity change must recreate the slot"
    assert fresh.bars_seen == 0 and fresh.state == aslots.WARMING_UP


def test_parse_rejects_never_apply_and_invalid():
    with pytest.raises(aslots.NeverApplyReject):
        aslots.parse_slots_config({**MANIFEST_V1, "mode": "live"})
    with pytest.raises(aslots.NeverApplyReject):
        aslots.parse_slots_config({**MANIFEST_V1, "account_id": 999})
    with pytest.raises(aslots.SlotConfigError):
        aslots.parse_slots_config({"schema": "wrong", "slots": []})
    with pytest.raises(aslots.SlotConfigError):
        aslots.parse_slots_config({**MANIFEST_V1, "slots": [
            {"slot_id": "x", "symbol": "EURUSD", "timeframe": 5, "strategy": "s",
             "wat": 1},
        ]})
    with pytest.raises(aslots.SlotConfigError):
        aslots.parse_slots_config({**MANIFEST_V1, "slots": [
            {"slot_id": "x", "symbol": "EURUSD", "timeframe": 0, "strategy": "s"},
        ]})
    # S6: an unseen strategy name is ADMITTED — there is no name registry.
    configs = aslots.parse_slots_config({"schema": "ame.slots/1", "slots": [
        {"slot_id": "n", "symbol": "usdjpy", "timeframe": 15,
         "strategy": "qualifier-g7-never-hardcoded", "params": {"k": [1, 2]}},
    ]})
    assert configs[0].symbol == "USDJPY" and configs[0].strategy == "qualifier-g7-never-hardcoded"


# ---------------------------------------------------------------------------
# engine-level — REQ AME-3 hot-toggle contract
# ---------------------------------------------------------------------------


def test_apply_under_5s_no_restart_session_stable(tmp_path):
    cfg, engine = _boot_engine(tmp_path)  # booted with NO manifest yet
    assert engine._slot_table.snapshot() == {}
    sid_before = engine._session_id
    handle_before = engine._handle

    t0 = time.monotonic()
    _atomic_write_yaml(cfg.watched_config, MANIFEST_V1)
    applied = _wait_until(lambda: "eurusd-m5-alpha" in engine._slot_table.snapshot())
    latency = time.monotonic() - t0

    assert applied, "watched-config drop must hot-apply without restart"
    assert latency < 5.0, f"REQ AME-3: apply must land <5s p95, took {latency:.2f}s"
    assert engine._session_id == sid_before, "session id must be stable across applies"
    assert engine._handle is handle_before, "no restart: the session handle is untouched"

    def _status():
        return json.loads((cfg.account_log_dir / "status.json").read_text())
    assert _wait_until(lambda: (
        _status().get("slots", {}).get("eurusd-m5-alpha") is not None
    )), "status must carry the hot-applied slot after a heartbeat refresh"
    snap = _status()
    assert snap["session"]["session_id"] == sid_before
    assert "eurusd-m5-alpha" in snap["slots"]
    assert engine._config_watcher.stats()["applies"] >= 1
    assert any(e["kind"] == "applied" for e in engine._config_watcher.stats()["journal"])
    engine.shutdown()


def test_identical_and_comment_only_reapply_strict_noop(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    cfg, engine = _boot_engine(tmp_path, MANIFEST_V1)
    table = engine._slot_table
    slot = table.slots["eurusd-m5-alpha"]
    _feed_closed_bars(engine._hub, bars=2)
    bars_before, evals_before = slot.bars_seen, slot.evaluations
    assert bars_before >= 2

    # identical bytes: hash-gated -> nothing happens at all
    r1 = engine._config_watcher.reapply()
    assert r1 is None, "identical-content re-apply must be a strict no-op"
    assert table.slots["eurusd-m5-alpha"] is slot
    assert slot.bars_seen == bars_before

    # comment-only edit: NEW hash, identity-equal -> strict noop, journaled
    comment_doc = {"comment": "operator note only", **MANIFEST_V1}
    _atomic_write_yaml(cfg.watched_config, comment_doc)
    assert _wait_until(lambda: any(
        e["kind"] == "noop" for e in engine._config_watcher.stats()["journal"]
    )), "identity-equal drop must be journaled as noop"
    assert table.slots["eurusd-m5-alpha"] is slot, "slot object preserved"
    assert slot.bars_seen == bars_before, "bar/warmup state preserved"
    assert slot.evaluations == evals_before
    engine.shutdown()


def test_slots_evaluate_through_hub_after_warmup(tmp_path):
    cfg, engine = _boot_engine(tmp_path, MANIFEST_V1)
    _feed_closed_bars(engine._hub, bars=3)
    slot = engine._slot_table.slots["eurusd-m5-alpha"]
    assert slot.bars_seen == 3
    assert slot.evaluations >= 2  # warmup 2 bars, then active evaluations
    def _status_state():
        snap = json.loads((cfg.account_log_dir / "status.json").read_text())
        return snap["slots"].get("eurusd-m5-alpha", {}).get("state")
    assert _wait_until(lambda: _status_state() == "active"), (
        "status snapshot must show the slot active after warmup"
    )
    engine.shutdown()


# ---------------------------------------------------------------------------
# m3 — hot-toggle edges: never-apply, closing-only, last-good, S6, contract
# ---------------------------------------------------------------------------


def test_never_apply_drop_rejected_loud_journaled_last_good_keeps_running(tmp_path, caplog):
    """REQ AME-3: mode/account/kill-state in a hot drop is a LOUD reject;
    the last-good config keeps running untouched."""
    caplog.set_level(logging.ERROR)
    cfg, engine = _boot_engine(tmp_path, MANIFEST_V1)
    table = engine._slot_table
    slot = table.slots["eurusd-m5-alpha"]
    _feed_closed_bars(engine._hub, bars=2)
    bars_before = slot.bars_seen

    for poison in ({"mode": "live"}, {"account_id": int(SYNTHETIC_ACCOUNT_C)}, {"kill_state": "halted"}):
        _atomic_write_yaml(cfg.watched_config, {**MANIFEST_V1, **poison})
        assert _wait_until(lambda p=poison: any(
            e["kind"] == "rejected_never_apply" and sorted(p)[0] in e["detail"]
            for e in engine._config_watcher.stats()["journal"]
        )), f"never-apply poison {poison} must be journaled as rejected_never_apply"

    loud = [r for r in caplog.records if "rejected_never_apply" in r.getMessage()]
    assert loud, "never-apply rejects must log loudly"
    assert engine._config_watcher.stats()["rejections"] >= 3
    assert table.slots["eurusd-m5-alpha"] is slot, "last-good slot object untouched"
    assert slot.bars_seen >= bars_before, "last-good slot still routing bars"
    assert engine._session_id == snap_session_id(cfg), "session untouched by rejects"

    # recovery: a clean drop applies normally afterwards
    _atomic_write_yaml(cfg.watched_config, MANIFEST_V1)
    assert _wait_until(lambda: any(
        e["kind"] == "noop" or e["kind"] == "applied"
        for e in engine._config_watcher.stats()["journal"][-2:]
    ))
    engine.shutdown()


def snap_session_id(cfg):
    return json.loads((cfg.account_log_dir / "status.json").read_text())["session"]["session_id"]


def test_invalid_config_keeps_last_good_then_recovers(tmp_path, caplog):
    """REQ AME-3: invalid drops (bad schema / unknown key / malformed yaml /
    non-mapping) reject LOUD and keep last-good; a later clean drop applies."""
    caplog.set_level(logging.ERROR)
    cfg, engine = _boot_engine(tmp_path, MANIFEST_V1)
    table = engine._slot_table
    slot = table.slots["eurusd-m5-alpha"]
    _feed_closed_bars(engine._hub, bars=2)
    bars_before = slot.bars_seen

    bad_docs = [
        {"schema": "ame.slots/999", "slots": []},
        {**MANIFEST_V1, "slots": [{**MANIFEST_V1["slots"][0], "symbol": ""}]},
        {**MANIFEST_V1, "mystery_key": True},
    ]
    for bad in bad_docs:
        _atomic_write_yaml(cfg.watched_config, bad)
        assert _wait_until(lambda: engine._config_watcher.stats()["rejections"] >= 1)

    # malformed yaml (not parseable at all)
    path = cfg.watched_config
    path.write_text("slots: [unclosed")
    assert _wait_until(lambda: engine._config_watcher.stats()["rejections"] >= 2)

    # non-mapping yaml
    path.write_text("- just\n- a\n- list")
    assert _wait_until(lambda: engine._config_watcher.stats()["rejections"] >= 3)

    assert [r for r in caplog.records if "keeping last-good" in r.getMessage()], (
        "invalid drops must log the keep-last-good decision loudly"
    )
    assert table.slots["eurusd-m5-alpha"] is slot
    assert slot.bars_seen >= bars_before, "last-good kept running through bad drops"

    # recovery: valid new content applies after the bad streak
    recovered = {
        "schema": "ame.slots/1",
        "slots": [MANIFEST_V1["slots"][0],
                  {"slot_id": "eurusd-m5-beta", "symbol": "EURUSD", "timeframe": 5,
                   "strategy": "beta-qualifier", "enabled": True, "warmup_bars": 1}],
    }
    _atomic_write_yaml(path, recovered)
    assert _wait_until(lambda: "eurusd-m5-beta" in table.snapshot())
    engine.shutdown()


def test_disable_with_open_position_closing_only_until_flat(tmp_path):
    """REQ AME-3: disable with open positions -> CLOSING_ONLY (no new
    evaluations) until the positions provider reports flat -> DISABLED."""
    positions = {"open": 1}
    watched = tmp_path / "watched" / "manifest.yaml"
    _atomic_write_yaml(watched, MANIFEST_V1)
    cfg = acp.AMEConfig(
        account_id=ACCT_SLOT_A, mode="paper", log_dir=tmp_path,
        poll_interval=0.05, heartbeat_interval=0.2,
        symbols=("EURUSD",), timeframes=(5,), watched_config=watched,
    )
    engine = ame.AMEEngine(
        cfg, session_layer=asl.MockSessionLayer(),
        positions_provider=lambda: positions["open"],
    )
    assert engine.boot() == ame.EXIT_OK
    table = engine._slot_table
    slot = table.slots["eurusd-m5-alpha"]
    _feed_closed_bars(engine._hub, bars=2)
    assert slot.state == aslots.ACTIVE
    evals_active = slot.evaluations

    _atomic_write_yaml(watched, {
        "schema": "ame.slots/1",
        "slots": [{**MANIFEST_V1["slots"][0], "enabled": False}],
    })
    assert _wait_until(lambda: slot.state == aslots.CLOSING_ONLY), (
        "disable with open positions must enter closing-only"
    )
    evals_closing = slot.evaluations
    _feed_closed_bars(engine._hub, bars=2, start_offset=3)
    assert slot.state == aslots.CLOSING_ONLY, "still holding until flat"
    assert slot.evaluations == evals_closing, "closing-only must not evaluate"
    assert engine._session_id == snap_session_id(cfg), "no restart through closing-only"

    positions["open"] = 0  # the book goes flat
    _feed_closed_bars(engine._hub, bars=1, start_offset=6)
    assert _wait_until(lambda: slot.state == aslots.DISABLED), (
        "flat book completes the disable"
    )
    engine.shutdown()


def test_s6_yaml_drop_admits_new_qualifier_zero_code(tmp_path):
    """S6: a brand-new qualifier (never hardcoded anywhere) is admitted by a
    plain yaml drop with ZERO code changes — from a boot that had no
    manifest at all."""
    cfg, engine = _boot_engine(tmp_path)  # no manifest at boot
    assert engine._slot_table.snapshot() == {}

    qualifier = "qualifier-g7-never-hardcoded-anywhere"
    drop = {
        "schema": "ame.slots/1",
        "slots": [{
            "slot_id": "usdjpy-m15-s6",
            "symbol": "USDJPY",
            "timeframe": 15,
            "strategy": qualifier,
            "enabled": True,
            "warmup_bars": 1,
            "hopper_wave_id": "s6-drop-demo",
            "params": {"source": "yaml-drop-only"},
        }],
    }
    t0 = time.monotonic()
    _atomic_write_yaml(cfg.watched_config, drop)
    assert _wait_until(lambda: "usdjpy-m15-s6" in engine._slot_table.snapshot())
    assert time.monotonic() - t0 < 5.0
    snap_slot = engine._slot_table.snapshot()["usdjpy-m15-s6"]
    assert snap_slot["strategy"] == qualifier
    assert snap_slot["state"] == aslots.WARMING_UP
    assert snap_slot["hopper_wave_id"] == "s6-drop-demo"
    engine.shutdown()


def test_repo_manifest_is_a_valid_drop():
    """The committed watched manifest for account ACCT_SLOT_A must parse,
    validate, and apply exactly like an operator drop (zero code changes)."""
    from pathlib import Path as _P
    repo_root = _P(asl.__file__).resolve().parents[2]
    manifest = repo_root / "config" / "engines" / "slot-a" / "watched" / "manifest.yaml"  # card b3a20b79: dir aliased to slot name
    doc = yaml.safe_load(manifest.read_bytes())
    table = aslots.SlotTable()
    result = table.apply_config(doc)
    assert result["noop"] is False
    assert "eurusd-m5-demo" in table.snapshot()
    # and it is a strict no-op on re-apply (identity-equal)
    result2 = table.apply_config(doc)
    assert result2["noop"] is True


# ---------------------------------------------------------------------------
# shared hopper contract fixture — both sides (card 4a5adf0f m3)
# ---------------------------------------------------------------------------


def test_contract_fixture_hopper_side_validate_entry():
    """Hopper side: the canonical envelope satisfies the hopper intake rules.

    Mirrored validator (fixture.hopper_side_validate): the hopper tree is
    UNTRACKED at main 5063638, so a clean checkout cannot import
    hopper.runner directly — the fixture pins the mirrored contract until
    the tree lands tracked.
    """
    entry = fixture.contract_hopper_entry()
    assert fixture.hopper_side_validate(entry) is None, "fixture envelope must be hopper-valid"
    broken = dict(entry, wave_id="not a slug!")
    assert fixture.hopper_side_validate(broken) == "wave_id must be a slug ([A-Za-z0-9_-])"
    assert fixture.hopper_side_validate({"wave_id": "x"}) == "missing required field: grid"


def test_contract_fixture_ame_side_parse_and_mapping():
    """AME side: the canonical manifest parses; the envelope maps to a slot."""
    configs = aslots.parse_slots_config(fixture.contract_manifest_doc())
    assert len(configs) == 1
    cfg = fixture.slot_config_from_hopper_entry(fixture.contract_hopper_entry())
    assert cfg.symbol == "EURUSD" and cfg.timeframe == 5
    assert cfg.hopper_wave_id == "ame-contract-fixture"
    assert cfg.params == {"entry": "bar-close", "risk": 0.25}


def test_contract_fixture_symbol_propagation_is_mandatory():
    """544550a7 lesson: symbol must propagate from envelope to slot, or the
    mapping fails LOUD — never silently borrow another envelope's symbol."""
    eurusd = fixture.slot_config_from_hopper_entry(
        {**fixture.contract_hopper_entry(), "symbol": "eurusd"})
    xauusd = fixture.slot_config_from_hopper_entry(
        {**fixture.contract_hopper_entry(), "symbol": "XAUUSD", "wave_id": "gold-wave"})
    assert eurusd.symbol == "EURUSD" and xauusd.symbol == "XAUUSD"
    assert eurusd.slot_id != xauusd.slot_id
    with pytest.raises(aslots.SlotConfigError):
        fixture.slot_config_from_hopper_entry(
            {**fixture.contract_hopper_entry(), "symbol": ""})
    with pytest.raises(aslots.SlotConfigError):
        fixture.slot_config_from_hopper_entry(
            {k: v for k, v in fixture.contract_hopper_entry().items() if k != "symbol"})
