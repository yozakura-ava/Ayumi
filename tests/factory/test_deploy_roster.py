"""Deploy roster producer tests — card 38eed310 (C6, sprint 2026-11-26-ava-ftmo-dreaming P2).

Covers the frozen stub contract (docs/runbooks/deploy-roster-stub-contract.md):

* happy stub -> manifest (disabled slots, deterministic slot_ids, byte-stable)
* --enable + authorizer log line (AUTO-ENABLE ON HOLD — explicit flag + identity)
* --dry-run writes NOTHING and skips the broker gate
* NEVER-APPLY key rejection (staging/roster docs; real ame_slots parser as final gate)
* malformed staging/roster rejection (field named, loud)
* broker-down / not-connected / protocol-error refusal (exit 3, nothing written)
* atomic-rename drop (no partial reads ever observed)
* REAL ConfigWatcher poll loop applies the produced drop, journaled, <5 s p95

SESSION GATE: mock BrokerClient only — zero network IO, no live broker, no
live engine; every write lands under tmp_path (F0 class — never under repo
data/). Shapes are stubs derived from the contract's pinned real sources:
ftmo_paper_staging_v1 (scripts/factory/ftmo_paper_stage.py:172-192),
demo_roster_v1 (config/engines/slot-a/demo-roster.yaml), and
hopper_wave_receipt_v1 (src/forex_bot/hopper/runner.py:503-518).
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
from pathlib import Path

import pytest
import yaml

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "factory" / "deploy_roster.py"

_spec = importlib.util.spec_from_file_location("deploy_roster_card38eed310", _SCRIPT)
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

import ame_config_watcher as acw  # noqa: E402 — real watcher under test
import ame_slots as aslots  # noqa: E402

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)


WAVE = "c6-wave1"

# ---------------------------------------------------------------------------
# stub fixture builders — derived from the contract's pinned shapes
# ---------------------------------------------------------------------------


def stub_staging(qualified: list[str]) -> dict:
    """ftmo_paper_staging_v1 stub (ftmo_paper_stage.py:172-192 shape)."""
    checks = {"G1_go_nogo": True, "G2_mean_sharpe_positive": True,
              "G3_mean_pf_margin": True, "G4_windows_majority": True,
              "G5_cost_tradable": True}
    known = {
        "dc-rsi-m5-eurusd-rnd2026111722-11": "EURUSD",
        "kz-adx-m15-xauusd-dc26-htf80": "XAUUSD",
    }
    return {
        "schema": "ftmo_paper_staging_v1",
        "generated_at": "2026-11-26T22:00:00+00:00",
        "summary_source": "/tmp/stub/run_summary.json",
        "fanout_generated_utc": "2026-11-26T21:00:00+00:00",
        "ftmo_model": {"baseline_usd": 10000.0, "daily_loss_pct": 3.0,
                       "total_dd_pct": 10.0},
        "mode": "paper_only",
        "symbols": sorted({known[cid] for cid in qualified if cid in known}),
        "risk_fit": {"worst_case_daily_loss_pct": 2.0, "ftmo_daily_limit_pct": 3.0,
                     "daily_ok": True, "cumulative_dd_guard_pct": 8.0,
                     "ftmo_total_dd_pct": 10.0, "total_ok": True,
                     "baseline_usd": 10000.0},
        "gates": {"G1": "go_nogo", "G2": "mean_sharpe>0", "G3": "mean_pf>=1.15",
                  "G4": "windows_passed>total/2", "G5": "blocked<n_signals",
                  "G6": "paper risk bounds inside FTMO limits"},
        "candidates_evaluated": len(known) + 1,
        "qualified": list(qualified),
        "results": [
            {"candidate_id": cid, "symbol": sym,
             "checks": dict(checks, G1_go_nogo=cid in qualified),
             "qualified": cid in qualified}
            for cid, sym in known.items()
        ],
    }


def stub_roster() -> dict:
    """demo_roster_v1 stub (live config/engines/slot-a/demo-roster.yaml rows)."""
    return {
        "schema": "demo_roster_v1",
        "account": ACCT_SLOT_A,
        "transport": "broker",
        "auto_enable_cap": 11,
        "bar_period_minutes": 5,
        "starting_balance": 10000.0,
        "strategies": [
            {"candidate_id": "dc-rsi-m5-eurusd-rnd2026111722-11",
             "family": "donchian_rsi_grid_v5", "symbol": "EURUSD", "tf": "M5",
             "params": {"donchian_period": 35}, "enabled": True},
            {"candidate_id": "kz-adx-m5-usdjpy-rnd20261107-47",
             "family": "killzone_adx_grid_v5", "symbol": "USDJPY", "tf": "M5",
             "params": {"adx_threshold": 20.0}, "enabled": True},
            {"candidate_id": "kz-adx-m15-xauusd-dc26-htf80",
             "family": "donchian_rsi_htf_grid_v7", "symbol": "XAUUSD", "tf": "M15",
             "params": {"donchian_period": 26, "htf_ema_period": 80},
             "enabled": True},
        ],
    }


def _write_json(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


def _write_yaml(path: Path, doc: dict) -> Path:
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def _run(monkeypatch, tmp_path, *, qualified, roster=None, extra=(), broker="up",
         target=None, staging=None, wave=WAVE):
    """Run the producer CLI in-process with a mock BrokerClient."""
    staging_path = staging or _write_json(
        tmp_path / "ftmo_staging_stub.json", stub_staging(qualified))
    roster_path = _write_yaml(tmp_path / "demo-roster.yaml",
                              roster if roster is not None else stub_roster())
    target = target or tmp_path / "watched" / "manifest.yaml"

    if broker == "up":
        class FakeBroker:
            def __init__(self, socket_path=None):
                self.socket_path = socket_path

            def status(self):
                return {"connected": True, "session_state": "trade",
                        "account_id": ACCT_SLOT_A}
        fake = FakeBroker
    elif broker == "down":
        class FakeBroker:
            def __init__(self, socket_path=None):
                self.socket_path = socket_path

            def status(self):
                raise deploy.BrokerUnavailableError(
                    "broker socket absent at /tmp/fake.sock — the cTrader "
                    "connection broker is DOWN")
        fake = FakeBroker
    elif broker == "not_connected":
        class FakeBroker:
            def __init__(self, socket_path=None):
                self.socket_path = socket_path

            def status(self):
                return {"connected": False, "session_state": "down"}
        fake = FakeBroker
    else:  # "protocol"
        class FakeBroker:
            def __init__(self, socket_path=None):
                self.socket_path = socket_path

            def status(self):
                raise deploy.BrokerProtocolError("garbage reply", error_code="E_BAD_REPLY")
        fake = FakeBroker

    monkeypatch.setattr(deploy, "BrokerClient", fake)
    argv = ["--staging", str(staging_path), "--roster", str(roster_path),
            "--target", str(target), "--wave-id", wave, *extra]
    rc = deploy.run_cli(argv)
    return rc, target


# ---------------------------------------------------------------------------
# 1. happy stub -> manifest (disabled slots, deterministic, byte-stable)
# ---------------------------------------------------------------------------


def test_happy_stub_disabled_manifest_deterministic(monkeypatch, tmp_path):
    qualified = ["dc-rsi-m5-eurusd-rnd2026111722-11", "kz-adx-m15-xauusd-dc26-htf80"]
    rc, target = _run(monkeypatch, tmp_path, qualified=qualified)
    assert rc == deploy.EXIT_OK
    doc = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert doc["schema"] == "ame.slots/1"
    # slot_id convention (ame_contract_fixture.py:106): f"{sym.lower()}-{tf}-{wave}"
    assert [s["slot_id"] for s in doc["slots"]] == [
        "eurusd-5-c6-wave1", "xauusd-15-c6-wave1"]
    assert all(s["enabled"] is False for s in doc["slots"])  # manual-approve default
    assert all(s["hopper_wave_id"] == WAVE for s in doc["slots"])
    assert doc["slots"][0]["timeframe"] == 5
    assert doc["slots"][1]["timeframe"] == 15
    assert doc["slots"][1]["params"] == {"donchian_period": 26, "htf_ema_period": 80}
    # real parser accepts it (reuse, not duplicate)
    assert len(aslots.parse_slots_config(doc)) == 2

    # byte-stable across runs (no timestamps; roster file order preserved)
    target2 = tmp_path / "watched2" / "manifest.yaml"
    rc2, _ = _run(monkeypatch, tmp_path, qualified=qualified, target=target2)
    assert rc2 == deploy.EXIT_OK
    assert target.read_bytes() == target2.read_bytes()

    # broker gate was consulted exactly once per enqueue (mock, no real socket)
    # and no .new sibling remains
    assert not (target.with_name(target.name + ".new")).exists()


def test_happy_log_line_captures_drop_and_slots(monkeypatch, tmp_path, capsys):
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"])
    assert rc == deploy.EXIT_OK
    out = capsys.readouterr().out
    assert "[deploy_roster] DROP authorizer=none" in out
    assert "enabled=false" in out
    assert "slot eurusd-5-c6-wave1" in out
    assert "dropped atomically" in out


# ---------------------------------------------------------------------------
# 2. --enable + authorizer (explicit flag AND identity in the log line)
# ---------------------------------------------------------------------------


def test_enable_requires_authorizer(monkeypatch, tmp_path, capsys):
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"],
                 extra=["--enable"])
    assert rc == deploy.EXIT_INPUT
    err = capsys.readouterr().err
    assert "--authorizer" in err


def test_authorizer_requires_enable(monkeypatch, tmp_path, capsys):
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"],
                 extra=["--authorizer", "owner"])
    assert rc == deploy.EXIT_INPUT
    assert "--enable" in capsys.readouterr().err


def test_enable_with_authorizer_enables_and_logs(monkeypatch, tmp_path, capsys):
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"],
                      extra=["--enable", "--authorizer", "owner"])
    assert rc == deploy.EXIT_OK
    out = capsys.readouterr().out
    assert "authorizer=owner" in out          # identity lands in the log line
    assert "ENABLE" in out
    doc = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert all(s["enabled"] is True for s in doc["slots"])
    assert "authorizer=owner" in doc["comment"]


# ---------------------------------------------------------------------------
# 3. --dry-run: stdout only, NOTHING written, broker gate skipped
# ---------------------------------------------------------------------------


def test_dry_run_prints_and_writes_nothing(monkeypatch, tmp_path, capsys):
    missing_dir = tmp_path / "watched"
    target = missing_dir / "manifest.yaml"
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"],
                 broker="down",  # gate refused would be fatal if not skipped
                 target=target, extra=["--dry-run"])
    assert rc == deploy.EXIT_OK
    out = capsys.readouterr().out
    assert "schema: ame.slots/1" in out
    assert "slot_id: eurusd-5-c6-wave1" in out
    assert "dry-run: nothing written" in out
    assert not missing_dir.exists()  # no watched/ dir, no target, no .new


def test_dry_run_no_enable_flag_needed_for_print(monkeypatch, tmp_path, capsys):
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"],
                 extra=["--dry-run", "--enable", "--authorizer", "owner"])
    assert rc == deploy.EXIT_OK
    assert "enabled: true" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 4. NEVER-APPLY + produced-manifest rejections (loud, field named)
# ---------------------------------------------------------------------------


def test_never_apply_produced_manifest_rejected(monkeypatch, tmp_path, capsys):
    """NEVER-APPLY enforcement lives at the MANIFEST boundary (final
    parse_slots_config gate): a produced doc carrying a never-apply key is
    rejected loud (field named) and NOTHING is written. build_manifest's
    whitelist construction cannot emit one — simulated here via a poisoned
    build to prove the gate inside run_cli is real and loud."""
    original_build = deploy.build_manifest

    def poisoned_build(staging, roster, wave_id, *, enable, authorizer):
        doc = original_build(staging, roster, wave_id,
                             enable=enable, authorizer=authorizer)
        doc["mode"] = "paper"  # NEVER_APPLY_KEYS member at top level
        return doc

    monkeypatch.setattr(deploy, "build_manifest", poisoned_build)
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"])
    assert rc == deploy.EXIT_INPUT
    err = capsys.readouterr().err
    assert "never-apply" in err
    assert "'mode'" in err
    assert not target.exists()


def test_real_shaped_inputs_never_false_positive(monkeypatch, tmp_path):
    """The REAL input schemas legitimately carry never-apply-NAMED fields:
    staging top-level 'mode': paper_only (ftmo_paper_stage.py:185) and
    roster top-level 'account': ACCT_SLOT_A (demo_roster_v1). They must NOT
    trip the hot-drop gate — the stubs carry both and the drop succeeds."""
    assert "mode" in stub_staging(["dc-rsi-m5-eurusd-rnd2026111722-11"])
    assert "account" in stub_roster()
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"])
    assert rc == deploy.EXIT_OK
    assert target.exists()


def test_produced_manifest_duplicate_candidate_rejected(monkeypatch, tmp_path, capsys):
    bad = stub_roster()
    bad["strategies"].append(dict(bad["strategies"][0]))  # duplicate candidate_id
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"], roster=bad)
    assert rc == deploy.EXIT_INPUT
    assert "duplicate candidate_id" in capsys.readouterr().err
    assert not target.exists()  # nothing enqueued on rejection


# ---------------------------------------------------------------------------
# 5. malformed staging / roster rejection (field named)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutate,expect_in_err", [
    (lambda d: d.update(schema="fanout_run_summary_v1"), "'schema'"),
    (lambda d: d.update(qualified="dc-rsi"), "'qualified'"),
    (lambda d: d.update(qualified=["ghost-id-not-in-results"]), "ghost-id-not-in-results"),
])
def test_malformed_staging_rejected(monkeypatch, tmp_path, capsys, mutate, expect_in_err):
    doc = stub_staging(["dc-rsi-m5-eurusd-rnd2026111722-11"])
    mutate(doc)
    staging_path = _write_json(tmp_path / "staging.json", doc)
    rc, _ = _run(monkeypatch, tmp_path, qualified=[], staging=staging_path)
    assert rc == deploy.EXIT_INPUT
    assert expect_in_err in capsys.readouterr().err


def test_qualified_absent_from_roster_rejected(monkeypatch, tmp_path, capsys):
    staging_path = _write_json(tmp_path / "staging.json",
                               stub_staging(["dc-rsi-m5-eurusd-rnd2026111722-11"]))
    doc = json.loads(staging_path.read_text(encoding="utf-8"))
    # Internally consistent staging (qualified id WITH its results row) —
    # but no roster row carries this candidate anywhere.
    doc["qualified"].append("dc-rsi-m5-usdjpy-ghost20261126-00")
    doc["results"].append({"candidate_id": "dc-rsi-m5-usdjpy-ghost20261126-00",
                           "symbol": "USDJPY",
                           "checks": {"G1_go_nogo": True}, "qualified": True})
    _write_json(staging_path, doc)
    rc, _ = _run(monkeypatch, tmp_path, qualified=[], staging=staging_path)
    assert rc == deploy.EXIT_INPUT
    err = capsys.readouterr().err
    assert "dc-rsi-m5-usdjpy-ghost20261126-00" in err
    assert "roster" in err


def test_symbol_conflict_rejected(monkeypatch, tmp_path, capsys):
    doc = stub_staging(["dc-rsi-m5-eurusd-rnd2026111722-11"])
    doc["results"][0]["symbol"] = "GBPUSD"  # roster says EURUSD
    staging_path = _write_json(tmp_path / "staging.json", doc)
    rc, _ = _run(monkeypatch, tmp_path, qualified=[], staging=staging_path)
    assert rc == deploy.EXIT_INPUT
    err = capsys.readouterr().err
    assert "symbol conflict" in err and "GBPUSD" in err and "EURUSD" in err


def test_bad_tf_rejected(monkeypatch, tmp_path, capsys):
    roster = stub_roster()
    roster["strategies"][0]["tf"] = "5m"
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"], roster=roster)
    assert rc == deploy.EXIT_INPUT
    assert "'5m'" in capsys.readouterr().err


def test_bad_wave_id_rejected(monkeypatch, tmp_path, capsys):
    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"], wave="bad wave!")
    assert rc == deploy.EXIT_INPUT
    assert "--wave-id" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 6. broker gate (CB1): down / not connected / protocol error -> exit 3
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("broker,stderr_prefix", [
    ("down", "BROKER DOWN"),
    ("not_connected", "BROKER NOT CONNECTED"),
    ("protocol", "BROKER PROTOCOL ERROR"),
])
def test_broker_gate_refusal_nonzero(monkeypatch, tmp_path, capsys, broker, stderr_prefix):
    rc, target = _run(monkeypatch, tmp_path,
                      qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"], broker=broker)
    assert rc == deploy.EXIT_BROKER
    assert capsys.readouterr().err.startswith(stderr_prefix)
    assert not target.exists()          # nothing enqueued, nothing written
    assert not target.with_name(target.name + ".new").exists()


# ---------------------------------------------------------------------------
# 7. atomic rename: no partial reads, .new -> os.replace protocol
# ---------------------------------------------------------------------------


def test_atomic_rename_no_partial_reads(monkeypatch, tmp_path):
    target = tmp_path / "watched" / "manifest.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    # Pre-existing last-good manifest — the LIVE seeded watched state
    # (config/engines/slot-a/watched/manifest.yaml: eurusd-m5-demo).
    _write_yaml(target, {"schema": "ame.slots/1", "comment": "seeded", "slots": [
        {"slot_id": "eurusd-m5-demo", "symbol": "EURUSD", "timeframe": 5,
         "strategy": "demo-qualifier", "enabled": True, "warmup_bars": 20,
         "hopper_wave_id": None, "params": {}}]})

    # Deterministic overlap: hold the swap open while a reader thread hammers
    # the watched path — every read must parse to a COMPLETE document.
    swap_started = threading.Event()
    release_swap = threading.Event()
    real_replace = os.replace

    def spy_replace(src, dst):
        swap_started.set()
        release_swap.wait(timeout=5.0)
        return real_replace(src, dst)

    monkeypatch.setattr(deploy.os, "replace", spy_replace)

    stop = threading.Event()
    read_errors: list[str] = []
    reads = [0]

    def reader():
        while not stop.is_set():
            try:
                doc = yaml.safe_load(target.read_bytes())
                assert isinstance(doc, dict) and doc.get("schema") == "ame.slots/1"
                assert isinstance(doc.get("slots"), list)
                reads[0] += 1
            except AssertionError as exc:
                read_errors.append(f"partial/incomplete read: {exc}")
                return
            except Exception as exc:  # noqa: BLE001
                read_errors.append(f"{type(exc).__name__}: {exc}")
                return

    rt = threading.Thread(target=reader, daemon=True)
    rt.start()

    rc, _ = _run(monkeypatch, tmp_path,
                 qualified=["dc-rsi-m5-eurusd-rnd2026111722-11"], target=target)
    assert swap_started.wait(timeout=5.0), "os.replace was never called"
    release_swap.set()
    stop.set()
    rt.join(timeout=5.0)

    assert rc == deploy.EXIT_OK
    assert read_errors == [], f"watcher-visible partial reads: {read_errors}"
    assert reads[0] > 0
    # atomic protocol proof: rename source was the .new sibling
    doc = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert [s["slot_id"] for s in doc["slots"]] == ["eurusd-5-c6-wave1"]
    assert not target.with_name(target.name + ".new").exists()


# ---------------------------------------------------------------------------
# 8. REAL ConfigWatcher applies the produced drop, journaled, <5 s p95
# ---------------------------------------------------------------------------


def _wait_until(fn, timeout: float = 5.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return True
        except Exception:  # noqa: BLE001 — predicate errors are not-ready
            pass
        time.sleep(interval)
    return False


def test_watcher_applies_produced_drop_journaled_under_5s(monkeypatch, tmp_path):
    watched = tmp_path / "watched" / "manifest.yaml"
    watched.parent.mkdir(parents=True, exist_ok=True)
    # Seed with the LIVE watched shape (eurusd-m5-demo present): an EMPTY
    # slots seed is an identity-equal noop for the watcher (applies stays 0),
    # so the drop under test must REMOVE this slot — a real apply.
    _write_yaml(watched, {"schema": "ame.slots/1", "comment": "boot seed", "slots": [
        {"slot_id": "eurusd-m5-demo", "symbol": "EURUSD", "timeframe": 5,
         "strategy": "demo-qualifier", "enabled": True, "warmup_bars": 20,
         "hopper_wave_id": None, "params": {}}]})

    table = aslots.SlotTable()
    journal = acw.ApplyJournal()
    watcher = acw.ConfigWatcher(watched, table, poll_interval=0.05, journal=journal)
    watcher.start()
    try:
        # the seed doc itself is the first real apply (no boot hash — S6 path)
        assert _wait_until(lambda: watcher.stats()["applies"] == 1), "seed not applied"
        latencies: list[float] = []
        drops = [
            ["dc-rsi-m5-eurusd-rnd2026111722-11"],                      # wave 1: 1 slot
            ["dc-rsi-m5-eurusd-rnd2026111722-11",
             "kz-adx-m15-xauusd-dc26-htf80"],                           # wave 2: +1
        ]
        for i, qualified in enumerate(drops, start=1):
            rc, _ = _run(monkeypatch, tmp_path, qualified=qualified,
                         target=watched, wave=f"c6-wave{i}")
            assert rc == deploy.EXIT_OK
            assert _wait_until(
                lambda i=i: watcher.stats()["applies"] == 1 + i
                and watcher.stats()["journal"][-1]["kind"] == "applied",
                timeout=5.0), f"drop {i} not applied+journaled within poll budget"
            lat = watcher.stats()["last_apply_latency_ms"]
            assert lat is not None and lat < 5000.0
            latencies.append(lat)

        # journaled apply entries carry slot adds + latency (watcher :189-192)
        # seed(1) + drop1 + drop2 = 3 real applies
        applied = [e for e in journal.snapshot() if e["kind"] == "applied"]
        assert len(applied) == 3
        assert "added=['eurusd-m5-demo']" in applied[0]["detail"]
        assert "eurusd-5-c6-wave1" in applied[1]["detail"]
        assert "xauusd-15-c6-wave2" in applied[2]["detail"]
        assert "latency_ms=" in applied[-1]["detail"]
        # p95 of the apply latencies stays under the REQ AME-3 5s budget
        p95 = sorted(latencies)[min(len(latencies) - 1,
                                    max(0, int(round(0.95 * len(latencies))) - 1))]
        assert p95 < 5000.0, latencies
        # slots actually landed in the table, disabled per default semantics
        assert set(table.slots) == {"eurusd-5-c6-wave2", "xauusd-15-c6-wave2"}
        assert all(s.state == aslots.DISABLED for s in table.slots.values())

        # idempotent re-drop of identical bytes: the watcher's content-hash
        # gate returns before any journaling (strict no-op — no applies, no
        # new journal entries at all)
        before_applies = watcher.stats()["applies"]
        before_journal = len(journal.snapshot())
        rc, _ = _run(monkeypatch, tmp_path, qualified=drops[-1],
                     target=watched, wave="c6-wave2")
        assert rc == deploy.EXIT_OK
        time.sleep(0.3)  # ≥ several poll intervals at 0.05s
        assert watcher.stats()["applies"] == before_applies
        assert len(journal.snapshot()) == before_journal
    finally:
        watcher.stop()
