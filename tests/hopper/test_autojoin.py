"""Unit tests for FTMO paper-gate qualifier auto-join (card 09c2f876).

Pure logic + tmp-path file I/O only: guard rails, cap behavior, family
dedup, duplicate refusal, symbol overlap, ledger append/count-verify
(HR43), and the roster-config write. No live units, no engine, no spawn.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from forex_bot.hopper import autojoin as aj
from forex_bot.hopper.autojoin import (
    AutoJoinRefusal,
    append_ledger,
    apply_decision,
    autojoin_qualifiers,
    candidate_to_roster_entry,
    check_guard_rails,
    join_candidate,
    read_autojoin_settings,
)

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)


def cand(cid="dc-rsi-m5-eurusd-rnd-test-01", family="dc-rsi", symbol="EURUSD",
         tf="M5", params=None):
    return {
        "candidate_id": cid, "family": family, "symbol": symbol,
        "timeframe": tf, "params": params or {"donchian_period": 20},
    }


def make_roster(n_enabled=0, auto_enable_cap=0):
    strategies = []
    for i in range(n_enabled):
        strategies.append({
            "candidate_id": f"seed-{i:02d}",
            "family": "killzone_adx_grid_v5",
            "symbol": "USDJPY",
            "tf": "M5",
            "params": {"adx_threshold": 20.0},
            "enabled": True,
        })
    return {
        "schema": "demo_roster_v1",
        "account": ACCT_SLOT_A,
        "auto_enable_cap": auto_enable_cap,
        "strategies": strategies,
    }


# ---------------- candidate → roster entry (G5 sanity) ----------------

def test_entry_mapping_slug_to_roster_family():
    e = candidate_to_roster_entry(cand())
    assert e["family"] == "donchian_rsi_grid_v5"
    assert e["symbol"] == "EURUSD" and e["tf"] == "M5"
    assert e["enabled"] is True


def test_entry_unknown_family_refused():
    with pytest.raises(AutoJoinRefusal) as ei:
        candidate_to_roster_entry(cand(family="mystery_family_v9"))
    assert ei.value.reason == "candidate_sanity"


def test_entry_non_whitelisted_tf_refused():
    with pytest.raises(AutoJoinRefusal) as ei:
        candidate_to_roster_entry(cand(tf="M30"))
    assert "engine-whitelisted" in ei.value.detail


def test_entry_missing_params_refused():
    with pytest.raises(AutoJoinRefusal) as ei:
        candidate_to_roster_entry(cand(params={"unrelated": 1}))
    assert "donchian_period" in ei.value.detail


def test_entry_htf_family_requires_both_params():
    c = cand(cid="dc-rsi-htf-m15-x-01", family="dc-rsi-htf", tf="M15",
             params={"donchian_period": 26})
    with pytest.raises(AutoJoinRefusal):
        candidate_to_roster_entry(c)
    c["params"]["htf_ema_period"] = 80
    assert candidate_to_roster_entry(c)["family"] == "donchian_rsi_htf_grid_v7"


def test_entry_missing_symbol_refused():
    with pytest.raises(AutoJoinRefusal):
        candidate_to_roster_entry(cand(symbol=""))


# ---------------- guard rails ----------------

def test_guard_duplicate_candidate_id_refused():
    roster = make_roster()
    roster["strategies"].append(dict(candidate_to_roster_entry(cand())))
    with pytest.raises(AutoJoinRefusal) as ei:
        check_guard_rails(roster, candidate_to_roster_entry(cand()))
    assert ei.value.reason == "duplicate_candidate_id"


def test_guard_soft_cap_refused():
    roster = make_roster(n_enabled=20)
    with pytest.raises(AutoJoinRefusal) as ei:
        check_guard_rails(roster, candidate_to_roster_entry(cand()), soft_cap=20)
    assert ei.value.reason == "roster_soft_cap"


def test_guard_soft_cap_default_is_20():
    assert aj.DEFAULT_SOFT_CAP == 20
    roster = make_roster(n_enabled=20)
    with pytest.raises(AutoJoinRefusal):
        check_guard_rails(roster, candidate_to_roster_entry(cand()))


def test_guard_family_dedup_max_two_per_family_symbol():
    roster = make_roster()
    roster["strategies"] += [
        {"candidate_id": "dc-rsi-m5-eurusd-a", "family": "donchian_rsi_grid_v5",
         "symbol": "EURUSD", "tf": "M5", "params": {"donchian_period": 20}, "enabled": True},
        {"candidate_id": "dc-rsi-m5-eurusd-b", "family": "donchian_rsi_grid_v5",
         "symbol": "EURUSD", "tf": "M5", "params": {"donchian_period": 30}, "enabled": True},
    ]
    with pytest.raises(AutoJoinRefusal) as ei:
        check_guard_rails(roster, candidate_to_roster_entry(cand()),
                          max_per_family_symbol=2)
    assert ei.value.reason == "family_dedup"
    # below the limit: one same-family/symbol entry → allowed
    roster["strategies"].pop()
    check_guard_rails(roster, candidate_to_roster_entry(cand()),
                      max_per_family_symbol=2)


def test_guard_disabled_entries_do_not_count():
    roster = make_roster(n_enabled=19)
    roster["strategies"].append({
        "candidate_id": "dc-off", "family": "donchian_rsi_grid_v5",
        "symbol": "EURUSD", "tf": "M5", "params": {"donchian_period": 20},
        "enabled": False,
    })
    check_guard_rails(roster, candidate_to_roster_entry(cand()))  # no raise


def test_guard_symbol_overlap_margin_sanity():
    roster = make_roster()
    roster["strategies"] += [
        {"candidate_id": f"seed-sym-{i}", "family": "killzone_adx_grid_v5",
         "symbol": "EURUSD", "tf": "M5", "params": {"adx_threshold": 20.0},
         "enabled": True}
        for i in range(4)
    ]
    with pytest.raises(AutoJoinRefusal) as ei:
        check_guard_rails(roster, candidate_to_roster_entry(cand()),
                          max_concurrent_per_symbol=4)
    assert ei.value.reason == "symbol_overlap"


def test_join_candidate_returns_decision_not_exception():
    roster = make_roster(n_enabled=20)
    d = join_candidate(roster, candidate_to_roster_entry(cand()))
    assert d.joined is False and d.reason == "roster_soft_cap"
    roster = make_roster(n_enabled=1)
    d = join_candidate(roster, candidate_to_roster_entry(cand()))
    assert d.joined is True and d.reason == "joined"


# ---------------- apply + cap behavior ----------------

def test_apply_decision_appends_and_raises_cap():
    roster = make_roster(n_enabled=3, auto_enable_cap=11)
    entry = candidate_to_roster_entry(cand())
    d = join_candidate(roster, entry)
    apply_decision(roster, d, entry)
    assert roster["strategies"][-1]["candidate_id"] == cand()["candidate_id"]
    assert roster["auto_enable_cap"] == 12


def test_apply_decision_cap_never_exceeds_soft_cap():
    roster = make_roster(n_enabled=19, auto_enable_cap=20)
    roster["autojoin"] = {"soft_cap": 20}
    entry = candidate_to_roster_entry(cand())
    d = join_candidate(roster, entry)
    apply_decision(roster, d, entry)
    assert roster["auto_enable_cap"] == 20


# ---------------- settings / deploy gate ----------------

def test_settings_defaults_and_auto_deploy_off_by_default():
    s = read_autojoin_settings(make_roster())
    assert s == {"soft_cap": 20, "max_per_family_symbol": 2,
                 "max_concurrent_per_symbol": 4, "auto_deploy": False}


def test_settings_explicit_overrides():
    roster = make_roster()
    roster["autojoin"] = {"soft_cap": 25, "max_per_family_symbol": 3,
                          "max_concurrent_per_symbol": 5, "auto_deploy": True}
    s = read_autojoin_settings(roster)
    assert s == {"soft_cap": 25, "max_per_family_symbol": 3,
                 "max_concurrent_per_symbol": 5, "auto_deploy": True}


def test_settings_garbage_values_fall_back_to_defaults():
    roster = make_roster()
    roster["autojoin"] = {"soft_cap": "many", "auto_deploy": "yes"}
    s = read_autojoin_settings(roster)
    assert s["soft_cap"] == 20
    assert s["auto_deploy"] is True  # flag presence is deliberate


# ---------------- ledger (HR43 append-safe + count-verify) ----------------

def test_ledger_append_and_count_verify(tmp_path):
    led = tmp_path / "autojoin_ledger.jsonl"
    lines = [{"schema": "autojoin_ledger_v1", "candidate_id": f"c{i}",
              "decision": "joined"} for i in range(3)]
    assert append_ledger(lines, led) == 3
    stored = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert len(stored) == 3
    assert append_ledger(lines[:1], led) == 1
    stored = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert len(stored) == 4


def test_ledger_empty_write_is_noop(tmp_path):
    led = tmp_path / "never.jsonl"
    assert append_ledger([], led) == 0
    assert not led.exists()


# ---------------- end-to-end autojoin_qualifiers ----------------

def _write_roster(tmp_path: Path, roster: dict) -> Path:
    p = tmp_path / "demo-roster.yaml"
    p.write_text(yaml.safe_dump(roster, sort_keys=False))
    return p


def test_autojoin_happy_path_writes_config_and_ledger(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=3, auto_enable_cap=11))
    led = tmp_path / "led.jsonl"
    c2 = cand(cid="kz-adx-m5-gbpusd-t1", family="kz-adx", symbol="GBPUSD",
              params={"adx_threshold": 24.0})
    summary = autojoin_qualifiers([cand(), c2], source_batch="wave-test-1",
                                  roster_path=rp, ledger_path=led)
    assert summary.roster_changed is True
    assert summary.auto_deploy is False          # deploy stays Ava-gated
    assert summary.auto_enable_cap == 13         # 11 + 2 joins
    roster = yaml.safe_load(rp.read_text())
    ids = [s["candidate_id"] for s in roster["strategies"]]
    assert cand()["candidate_id"] in ids and c2["candidate_id"] in ids
    new = [s for s in roster["strategies"] if s["candidate_id"] == cand()["candidate_id"]]
    assert new[0]["enabled"] is True
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert len(lines) == 2
    assert all(ln["schema"] == "autojoin_ledger_v1" for ln in lines)
    assert {ln["decision"] for ln in lines} == {"joined"}
    assert all(ln["source_batch"] == "wave-test-1" for ln in lines)
    assert all("at" in ln for ln in lines)       # timestamp present


def test_autojoin_refusals_ledgered_and_config_untouched(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    before = rp.read_text()
    led = tmp_path / "led.jsonl"
    # dup + sanity-broken candidate in the same batch
    batch = [
        cand(),
        cand(cid="dup-1"),                       # no dup yet in batch, joins...
        cand(cid="bad-tf", tf="M30"),            # sanity refusal
    ]
    summary = autojoin_qualifiers(batch, source_batch="wave-test-2",
                                  roster_path=rp, ledger_path=led)
    joined = [d for d in summary.decisions if d.joined]
    refused = [d for d in summary.decisions if not d.joined]
    assert len(joined) == 2
    assert refused and refused[0].reason == "candidate_sanity"
    roster = yaml.safe_load(rp.read_text())
    assert roster["auto_enable_cap"] == 7
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert [ln["decision"] for ln in lines] == ["joined", "joined", "refused"]
    assert before != rp.read_text()


def test_autojoin_all_refused_leaves_roster_unchanged_but_ledgered(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    before = rp.read_text()
    led = tmp_path / "led.jsonl"
    summary = autojoin_qualifiers(
        [cand(cid="dc-rsi-m5-eurusd-rnd-test-01")],   # same id as roster dup below
        source_batch="wave-test-3", roster_path=rp, ledger_path=led)
    rp_before_dup = rp.read_text()
    dup = dict(candidate_to_roster_entry(cand()))
    rp_txt = yaml.safe_load(rp_before_dup)
    rp_txt["strategies"].append(dup)
    rp.write_text(yaml.safe_dump(rp_txt, sort_keys=False))
    summary2 = autojoin_qualifiers(
        [cand(cid="dc-rsi-m5-eurusd-rnd-test-01")],
        source_batch="wave-test-4", roster_path=rp, ledger_path=led)
    assert summary.roster_changed is True           # first call joined
    assert summary2.roster_changed is False         # dup refused → no write
    assert summary2.auto_enable_cap is None
    assert rp.read_text() != before
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert lines[-1]["decision"] == "refused"
    assert lines[-1]["reason"] == "duplicate_candidate_id"


def test_autojoin_invalid_roster_schema_refused(tmp_path):
    rp = tmp_path / "bad.yaml"
    rp.write_text(yaml.safe_dump({"schema": "something_else", "strategies": []}))
    with pytest.raises(AutoJoinRefusal) as ei:
        autojoin_qualifiers([cand()], source_batch="wave-test-5",
                            roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert ei.value.reason == "roster_invalid"


def test_collect_candidate_artifacts_missing_yields_skeleton(tmp_path):
    d = tmp_path / "wave"
    (d / "candidates").mkdir(parents=True)
    (d / "candidates" / "a.json").write_text(json.dumps(cand(cid="a")))
    arts = aj.collect_candidate_artifacts(d, ["a", "ghost"])
    assert arts[0]["candidate_id"] == "a"
    assert arts[1] == {"candidate_id": "ghost"}


# ---------------- runner wiring (receipt + roster write, no real stages) ----

def test_runner_wave_autojoins_qualifiers(tmp_path, monkeypatch):
    """A wave whose FTMO gate qualifies a candidate must auto-join it to the
    roster and surface the decision in the receipt (card 09c2f876)."""
    from forex_bot.hopper import runner as runner_mod
    from forex_bot.hopper.runner import HopperRunner

    (tmp_path / "src").mkdir(exist_ok=True)
    q = tmp_path / "data" / "hopper-queue"
    for sub in ("pending", "active", "done", "failed", "receipts"):
        (q / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runner_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(runner_mod, "QUEUE_DIR", q)
    monkeypatch.setattr(runner_mod, "PENDING", q / "pending")
    monkeypatch.setattr(runner_mod, "ACTIVE", q / "active")
    monkeypatch.setattr(runner_mod, "DONE", q / "done")
    monkeypatch.setattr(runner_mod, "FAILED", q / "failed")
    monkeypatch.setattr(runner_mod, "RECEIPTS", q / "receipts")
    monkeypatch.setattr(runner_mod, "STATE_FILE", q / "state.json")
    monkeypatch.setattr(runner_mod, "LOG_FILE", q / "hopper_log.jsonl")
    monkeypatch.setattr(runner_mod, "LOCK_FILE", q / ".runner.lock")

    # roster with cap room
    roster = make_roster(n_enabled=1, auto_enable_cap=5)
    (tmp_path / "config" / "engines" / "slot-a").mkdir(parents=True)  # card b3a20b79: engine dirs are slot names
    _write_roster(tmp_path / "config" / "engines" / "slot-a", roster)

    def fake_spawn(cmd, cwd):
        out_dir = None
        if "--out-dir" in cmd:
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
        elif "--summary" in cmd:
            out_dir = Path(cmd[cmd.index("--summary") + 1]).parent
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
        s = " ".join(cmd)
        if out_dir is None:
            return 0, "DRY-RUN OK\n"
        if "run_fanout.py" in s:
            (out_dir.parent / "run_summary.json").write_text(json.dumps({
                "schema": "fanout_run_summary_v1",
                "funnel": {"completed": 1, "passed_wf_go_nogo": 1},
                "symbol": "EURUSD",
            }))
            return 0, "fanout ok\n"
        if "ftmo_paper_stage.py" in s:
            (out_dir / "ftmo_staging.json").write_text(json.dumps(
                {"schema": "ftmo_paper_staging_v1", "qualified": ["aj-cand-1"]}))
            (out_dir / "candidates").mkdir(exist_ok=True)
            (out_dir / "candidates" / "aj-cand-1.json").write_text(json.dumps(
                cand(cid="aj-cand-1")))
            return 0, "staged\n"
        return 0, "ok\n"

    r = HopperRunner(python_bin="python3", spawn=fake_spawn)
    grids = tmp_path / "grids"
    grids.mkdir(parents=True)
    (grids / "g.json").write_text("{}")
    entry = {"wave_id": "aj-wave", "grid": {"path": "grids/g.json"},
             "data_dir": "data", "priority": 100}
    (q / "pending" / "aj-wave.json").write_text(json.dumps(entry))
    receipt = r.process_wave(q / "pending" / "aj-wave.json")

    aj_note = receipt["gates"]["autojoin"]
    assert isinstance(aj_note, str) and "aj-cand-1" in aj_note
    assert json.loads(aj_note)["joined"] == ["aj-cand-1"]
    roster_after = yaml.safe_load(
        (tmp_path / "config" / "engines" / "slot-a" / "demo-roster.yaml").read_text())
    ids = [s["candidate_id"] for s in roster_after["strategies"]]
    assert "aj-cand-1" in ids
    assert roster_after["auto_enable_cap"] == 6
    led = tmp_path / "data" / "hopper" / "autojoin_ledger.jsonl"
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert lines[-1]["candidate_id"] == "aj-cand-1"
    assert lines[-1]["decision"] == "joined"


# ---------------- Rin r1: batch-aware guard rails ----------------

def test_r1_in_batch_duplicate_id_only_first_joins(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    led = tmp_path / "led.jsonl"
    dup = cand(cid="same-id")
    summary = autojoin_qualifiers([dup, dup], source_batch="rin-r1a",
                                  roster_path=rp, ledger_path=led)
    joined = [d.candidate_id for d in summary.decisions if d.joined]
    assert joined == ["same-id"]                    # NOT ['same-id', 'same-id']
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert [ln["decision"] for ln in lines] == ["joined", "refused"]
    assert lines[1]["reason"] == "duplicate_candidate_id"


def test_r1_batch_cannot_exceed_family_dedup(tmp_path):
    roster = make_roster(n_enabled=1, auto_enable_cap=9)
    roster["strategies"].append(
        {"candidate_id": "dc-rsi-m5-eurusd-existing", "family": "donchian_rsi_grid_v5",
         "symbol": "EURUSD", "tf": "M5", "params": {"donchian_period": 34},
         "enabled": True})
    rp = _write_roster(tmp_path, roster)
    # one EURUSD dc-rsi slot left (max 2/family/symbol); batch brings 2 more
    batch = [cand(cid=f"dc-rsi-m5-eurusd-b{i}") for i in range(2)]
    summary = autojoin_qualifiers(batch, source_batch="rin-r1b",
                                  roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert [d.joined for d in summary.decisions] == [True, False]
    assert summary.decisions[1].reason == "family_dedup"
    roster = yaml.safe_load(rp.read_text())
    eurusd_dc = [s for s in roster["strategies"]
                 if s["family"] == "donchian_rsi_grid_v5" and s["symbol"] == "EURUSD"]
    assert len(eurusd_dc) == 2


def test_r1_batch_cannot_exceed_symbol_cap(tmp_path):
    roster = make_roster(n_enabled=1)
    roster["strategies"] += [
        {"candidate_id": f"seed-eu-{i}", "family": "killzone_adx_grid_v5",
         "symbol": "EURUSD", "tf": "M5", "params": {"adx_threshold": 20.0},
         "enabled": True}
        for i in range(2)
    ]  # EURUSD enabled count = 2, cap 4 → batch of 3 must yield only 2 joins
    roster["autojoin"] = {"max_per_family_symbol": 10}  # isolate the symbol rail
    rp = _write_roster(tmp_path, roster)
    batch = [cand(cid=f"dc-rsi-m5-eurusd-c{i}") for i in range(3)]
    summary = autojoin_qualifiers(batch, source_batch="rin-r1c",
                                  roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert [d.joined for d in summary.decisions] == [True, True, False]
    assert summary.decisions[2].reason == "symbol_overlap"
    roster_after = yaml.safe_load(rp.read_text())
    assert sum(1 for s in roster_after["strategies"]
               if s["symbol"] == "EURUSD" and s["enabled"]) == 4


def test_r1_batch_cannot_exceed_soft_cap(tmp_path):
    roster = make_roster(n_enabled=18, auto_enable_cap=25)
    roster["autojoin"] = {"soft_cap": 20}
    rp = _write_roster(tmp_path, roster)
    batch = [cand(cid=f"dc-rsi-m5-gbpusd-d{i}", symbol="GBPUSD") for i in range(4)]
    summary = autojoin_qualifiers(batch, source_batch="rin-r1d",
                                  roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert [d.joined for d in summary.decisions] == [True, True, False, False]
    assert summary.decisions[2].reason == "roster_soft_cap"


# ---------------- Rin r2: engine-compatible tf whitelist ----------------

def test_r2_m240_qualifier_refused_not_written_as_h4(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    summary = autojoin_qualifiers(
        [cand(cid="dc-rsi-m240-eurusd-e1", tf="M240")],
        source_batch="rin-r2a", roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert summary.roster_changed is False
    assert summary.decisions[0].reason == "tf_not_joinable"
    lines = [json.loads(x) for x in (tmp_path / "l.jsonl").read_text().splitlines()]
    assert lines[0]["decision"] == "refused"       # ledgered refusal
    roster = yaml.safe_load(rp.read_text())
    assert all(s.get("tf") != "H4" for s in roster["strategies"])


def test_r2_m60_refused_with_base_bar_m5(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    roster_dict = yaml.safe_load(rp.read_text())
    roster_dict["bar_period_minutes"] = 5
    rp.write_text(yaml.safe_dump(roster_dict, sort_keys=False))
    summary = autojoin_qualifiers(
        [cand(cid="kz-adx-m60-gbpusd-e2", family="kz-adx", symbol="GBPUSD",
              tf="M60", params={"adx_threshold": 22.0})],
        source_batch="rin-r2b", roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert summary.decisions[0].reason == "tf_not_joinable"
    assert summary.roster_changed is False


def test_r2_m15_still_joins_and_written_in_m_format(tmp_path):
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=5))
    summary = autojoin_qualifiers(
        [cand(cid="dc-rsi-htf-m15-x-e3", family="dc-rsi-htf", tf="M15",
              params={"donchian_period": 26, "htf_ema_period": 80})],
        source_batch="rin-r2c", roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert summary.decisions[0].joined is True
    roster = yaml.safe_load(rp.read_text())
    e = [s for s in roster["strategies"] if s["candidate_id"] == "dc-rsi-htf-m15-x-e3"]
    assert e[0]["tf"] == "M15"


def test_r2_compatible_tf_set_follows_bar_period():
    assert aj.compatible_tf_minutes({"bar_period_minutes": 5}) == {5, 15}
    assert aj.compatible_tf_minutes({"bar_period_minutes": 15}) == {5, 15}
    assert aj.compatible_tf_minutes({}) == {5, 15}          # default bar M5
    assert aj.compatible_tf_minutes({"bar_period_minutes": 60}) == {60}
    assert aj.compatible_tf_minutes({"bar_period_minutes": 240}) == {240}


# ---------------- Rin r3: header/comment preservation ----------------

HEADER_LINES = [
    "# C3 demo roster — owner-ruling header (card 09c2f876 probe fixture)",
    "#",
    "# AUTO-ENABLE CAP (owner ruling 2026-11-17T17:15Z): paper-gate qualifiers",
    "# auto-enable up to auto_enable_cap CONCURRENT strategies.",
    "#",
    "# TRANSPORT SEAM (RULE #1 re-scope; CB2 merged dee95ca4): at cutover the",
    "# owner flips transport: broker + broker_socket.",
    "#",
    "# HOST PIN (AC5): the Open API host is NOT configurable here.",
]


def test_r3_header_survives_join(tmp_path):
    rp = tmp_path / "demo-roster.yaml"
    rp.write_text("\n".join(HEADER_LINES) + "\n\n" +
                  yaml.safe_dump(make_roster(n_enabled=1, auto_enable_cap=5),
                                 sort_keys=False))
    summary = autojoin_qualifiers([cand(cid="dc-rsi-m5-eurusd-f1")],
                                  source_batch="rin-r3",
                                  roster_path=rp, ledger_path=tmp_path / "l.jsonl")
    assert summary.roster_changed is True
    text = rp.read_text()
    for hl in HEADER_LINES:
        assert hl in text, f"header line lost: {hl}"
    # header still above the yaml body
    assert text.index(HEADER_LINES[0]) < text.index("schema:")
    assert "dc-rsi-m5-eurusd-f1" in text


def test_r3_header_survives_repeated_joins(tmp_path):
    rp = tmp_path / "demo-roster.yaml"
    rp.write_text("\n".join(HEADER_LINES) + "\n\n" +
                  yaml.safe_dump(make_roster(n_enabled=1, auto_enable_cap=9),
                                 sort_keys=False))
    autojoin_qualifiers([cand(cid="dc-rsi-m5-gbpusd-f2", symbol="GBPUSD")],
                        source_batch="rin-r3x1", roster_path=rp,
                        ledger_path=tmp_path / "l.jsonl")
    autojoin_qualifiers([cand(cid="dc-rsi-m5-usdjpy-f3", symbol="USDJPY")],
                        source_batch="rin-r3x2", roster_path=rp,
                        ledger_path=tmp_path / "l.jsonl")
    text = rp.read_text()
    assert all(hl in text for hl in HEADER_LINES)


def test_write_roster_flock_serializes_writers(tmp_path):
    import threading

    from forex_bot.hopper.autojoin import AutoJoinDecision
    rp = _write_roster(tmp_path, make_roster(n_enabled=1, auto_enable_cap=9))
    errors: list[str] = []

    def writer(cid: str) -> None:
        entry = candidate_to_roster_entry(cand(cid=cid))

        def mutate(r):
            apply_decision(r, AutoJoinDecision(cid, True, "joined", "", None, None, None),
                           entry)

        try:
            aj.update_roster(rp, mutate)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cid}: {exc}")

    ts = [threading.Thread(target=writer, args=(f"dc-rsi-m5-gbpusd-g{i}",),
                           kwargs={}, daemon=True) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=10)
    assert not errors
    roster = yaml.safe_load(rp.read_text())
    ids = {s["candidate_id"] for s in roster["strategies"]}
    assert {f"dc-rsi-m5-gbpusd-g{i}" for i in range(2)} <= ids


# ---------------- Rin r2/R4: flock covers the REAL autojoin RMW path -------

def test_r4_concurrent_autojoin_qualifiers_all_persist(tmp_path):
    """The flock must cover load→decide→apply→write of autojoin_qualifiers
    itself (not just write_roster): N concurrent joiners on the same roster
    must ALL land (Rin r2 probe: 8-way previously lost 7 of 8)."""
    import threading
    roster = make_roster(n_enabled=1, auto_enable_cap=25)
    roster["autojoin"] = {"max_per_family_symbol": 99,
                      "max_concurrent_per_symbol": 99,
                      "soft_cap": 40}  # isolate the concurrency rail
    rp = tmp_path / "demo-roster.yaml"
    rp.write_text("\n".join(HEADER_LINES) + "\n\n" +
                  yaml.safe_dump(roster, sort_keys=False))
    led = tmp_path / "led.jsonl"
    n = 8
    ids = [f"dc-rsi-m5-gbpusd-h{i}" for i in range(n)]
    errors: list[str] = []

    def joiner(cid: str) -> None:
        try:
            summary = autojoin_qualifiers(
                [cand(cid=cid, symbol="GBPUSD")],
                source_batch=f"rin-r4-{cid}", roster_path=rp, ledger_path=led)
            assert summary.decisions[0].joined is True
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cid}: {exc}")

    ts = [threading.Thread(target=joiner, args=(cid,), daemon=True) for cid in ids]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert not errors, errors
    roster = yaml.safe_load(rp.read_text())
    on_roster = {s["candidate_id"] for s in roster["strategies"]}
    assert set(ids) <= on_roster, f"lost joins: {set(ids) - on_roster}"
    assert roster["auto_enable_cap"] == 25 + n
    assert all(hl in rp.read_text() for hl in HEADER_LINES)  # header survives
    lines = [json.loads(x) for x in led.read_text().splitlines() if x.strip()]
    assert sum(1 for ln in lines if ln["decision"] == "joined") == n
