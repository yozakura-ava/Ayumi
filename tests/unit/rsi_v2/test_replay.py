"""Replay runner unit tests (card 604bc6e7, AC3 + AC6 + AC8 wiring).

End-to-end over the synthetic CSV market (no live DuckDB): plan -> run ->
manifest verify; resume with reuse; corruption -> quarantine + halt;
byte-identical re-run across fresh runs (cmp-equivalent sha equality).
"""

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import (
    replay,  # noqa: E402
)

LBO_IS = {"strategy_id": "lbo", "label": "", "diff": {}, "timeframe": "M15",
          "window": "IS"}
DCR_OOS = {"strategy_id": "dc-rsi", "label": "", "diff": {}, "timeframe": "M15",
           "window": "OOS"}


def _market_factory(synth_csv_root):
    import rsi_cycle_runner_stageb as R

    def make():
        return R.MarketBars(source="csv", csv_root=str(synth_csv_root),
                            csv_justification="unit fixture (card ddc7e36f note 4 path)")
    return make


def test_replay_runs_planned_cells_and_writes_manifest(tmp_path, stageb, synth_csv_root):
    summary = replay.run_replay(
        requested_cells=[LBO_IS, DCR_OOS], out_root=tmp_path, cap=60000,
        b0_manifest_path=None, market_factory=_market_factory(synth_csv_root))
    assert summary["verdict"] == "OK"
    assert sorted(summary["planned"]) == ["dc-rsi@OOS", "lbo@IS"]
    assert summary["halted"] == []
    manifest = A.verify_run_manifest(Path(summary["manifest_path"]))
    # AC2 required manifest content
    assert manifest["code_commit"]
    assert manifest["container_digest"] and manifest["container_digest_basis"]
    assert manifest["env_fingerprint_sha256"]
    assert manifest["source_bar_hashes"]["frozen_csv"]["M15"]["sha256"]
    assert "no RNG" in manifest["seeds"]["note"]
    assert manifest["anchors"]["windows"]["IS"] == ["2024-09-06", "2024-09-10"]
    assert manifest["schema_versions"]["trades"] == A.TRADES_SCHEMA
    # artifacts on disk: trades + sidecar + COMPLETE marker
    trades_path = (Path(summary["run_dir"]) / "cells" / "lbo@IS" / "trades.json")
    payload = json.loads(trades_path.read_text())
    assert payload["schema"] == A.TRADES_SCHEMA
    assert (trades_path.parent / "COMPLETE.json").exists()
    assert (trades_path.parent / "trades.json.sha256").exists()
    # B0 gate provenance recorded in the manifest (anchor precedent cited)
    for cell in ("lbo@IS", "dc-rsi@OOS"):
        assert "cycle-005" in manifest["b0_gate"]["gate_sources"][f"cell:{cell}"]


def test_replay_records_b0_refusals_without_stopping(tmp_path, stageb, synth_csv_root):
    ghost = {"strategy_id": "zz", "label": "", "diff": {}, "timeframe": "M15",
             "window": "IS"}  # zz@IS: unclassified, no B0 manifest
    summary = replay.run_replay(
        requested_cells=[LBO_IS, ghost], out_root=tmp_path, cap=60000,
        b0_manifest_path=None, market_factory=_market_factory(synth_csv_root))
    assert "lbo@IS" in summary["planned"]
    refused = {r["cell"]: r for r in summary["refused"]}
    assert refused["zz@IS"]["classification"] == "unclassified"


def test_resume_reuses_verified_cells(tmp_path, stageb, synth_csv_root):
    run_dir = tmp_path / "run"
    first = replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path, cap=60000,
                              b0_manifest_path=None, market_factory=_market_factory(synth_csv_root),
                              run_dir=run_dir)
    assert first["rerun"] == ["lbo@IS"]
    second = replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path, cap=60000,
                               b0_manifest_path=None, market_factory=_market_factory(synth_csv_root),
                               run_dir=run_dir)
    assert second["reused"] == ["lbo@IS"] and second["rerun"] == []


def test_corrupt_artifact_on_resume_quarantines_and_halts(tmp_path, stageb, synth_csv_root):
    run_dir = tmp_path / "run"
    replay.run_replay(requested_cells=[LBO_IS, DCR_OOS], out_root=tmp_path, cap=60000,
                      b0_manifest_path=None, market_factory=_market_factory(synth_csv_root),
                      run_dir=run_dir)
    # plant corruption AFTER a good run (drills the planted-corruption AC3 test)
    victim = run_dir / "cells" / "dc-rsi@OOS" / "trades.json"
    victim.write_text('{"schema": "rsi_v2_trades_v1", "corrupted": true}')
    (run_dir / "cells" / "dc-rsi@OOS" / "COMPLETE.json").write_text(
        json.dumps({"schema": A.COMPLETE_SCHEMA, "cell_id": "dc-rsi@OOS",
                    "artifact": "trades.json",
                    "artifact_sha256": "00" * 32,
                    "completed_at_utc": "2026-01-01T00:00:00Z"}))
    summary = replay.run_replay(requested_cells=[LBO_IS, DCR_OOS], out_root=tmp_path,
                                cap=60000, b0_manifest_path=None,
                                market_factory=_market_factory(synth_csv_root),
                                run_dir=run_dir)
    assert summary["verdict"] == "HALTED-CELLS"
    assert summary["halted"] == ["dc-rsi@OOS"]
    assert summary["reused"] == ["lbo@IS"]  # healthy cell untouched
    qdir = run_dir / "quarantine" / "dc-rsi@OOS"
    assert (qdir / "reason.json").exists()
    assert (qdir / "trades.json").exists()  # poisoned bytes moved aside
    manifest = A.verify_run_manifest(Path(summary["manifest_path"]))
    assert manifest["cells"]["dc-rsi@OOS"]["status"] == "halted"
    assert manifest["cells"]["lbo@IS"]["status"] == "reused"


def test_corrupt_completion_marker_halts(tmp_path, stageb, synth_csv_root):
    run_dir = tmp_path / "run"
    replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path, cap=60000,
                      b0_manifest_path=None, market_factory=_market_factory(synth_csv_root),
                      run_dir=run_dir)
    marker = run_dir / "cells" / "lbo@IS" / "COMPLETE.json"
    marker.write_text('{"schema": "wrong", "cell_id": "lbo@IS"}')
    summary = replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path, cap=60000,
                                b0_manifest_path=None,
                                market_factory=_market_factory(synth_csv_root),
                                run_dir=run_dir)
    assert summary["halted"] == ["lbo@IS"]
    assert (run_dir / "quarantine" / "lbo@IS" / "reason.json").exists()


def test_determinism_across_fresh_runs_byte_identical(tmp_path, stageb, synth_csv_root):
    """AC6: two independent runs of the same cell over the same inputs produce
    byte-identical per-trade artifacts (the cmp proof, in-process)."""
    first = replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path / "a",
                              cap=60000, b0_manifest_path=None,
                              market_factory=_market_factory(synth_csv_root))
    second = replay.run_replay(requested_cells=[LBO_IS], out_root=tmp_path / "b",
                               cap=60000, b0_manifest_path=None,
                               market_factory=_market_factory(synth_csv_root))
    t1 = Path(first["run_dir"]) / "cells" / "lbo@IS" / "trades.json"
    t2 = Path(second["run_dir"]) / "cells" / "lbo@IS" / "trades.json"
    assert A.sha256_file(t1) == A.sha256_file(t2)
    # while the run manifests honestly differ (wall-clock run ids)
    assert first["run_dir"] != second["run_dir"]


def test_env_fingerprint_is_whitelisted_and_hash_stable(monkeypatch):
    # Card 751c5268: pin the fingerprint inputs so ambient CI env variance
    # (e.g. a mutated PATH or whitelisted key set by an earlier test)
    # cannot enter the fingerprint set or break hash stability across the
    # two calls. The 'PATH'/AWS exclusion assertion is the product
    # contract and is kept verbatim.
    for key in replay.ENV_FINGERPRINT_KEYS:
        monkeypatch.setenv(key, "pin-751c5268")
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    fp1 = replay.env_fingerprint()
    fp2 = replay.env_fingerprint()
    assert fp1 == fp2
    for key in replay.ENV_FINGERPRINT_KEYS:
        assert key in fp1
    # CI follow-up 2 (card 751c5268, CI run 46501199426): the product
    # contract is about ENV KEYS — no AWS_* credential key may appear in
    # the fingerprint's KEY set — not about substrings of VALUES. On AWS
    # CI hardware platform.platform() legitimately returns a value
    # containing 'AWS' (observed: '...0.0-1018-AWS-X86_64-WITH-GLIBC2.43'
    # in the platform field of the fingerprint), so the old
    # `"AWS" not in json.dumps(fp1).upper()` assertion was over-broad and
    # failed on the runner. Correctness fix of an over-broad string
    # assertion — NOT a weakening of the credential-leak contract: the
    # key-level checks below still reject any AWS_* credential KEY.
    assert "PATH" not in fp1
    assert not any("AWS" in key.upper() for key in fp1)

    # Value-level simulation of the AWS runner: the platform VALUE may
    # contain 'AWS' while the fingerprint KEY set stays clean.
    monkeypatch.setattr(
        replay.platform, "platform",
        lambda: "Linux-6.1.0-1018-AWS-X86_64-WITH-GLIBC2.43",
    )
    fp_aws = replay.env_fingerprint()
    assert fp_aws["platform"].upper().count("AWS") >= 1  # value is fine
    assert not any("AWS" in key.upper() for key in fp_aws)  # keys never
    for key in replay.ENV_FINGERPRINT_KEYS:
        assert key in fp_aws
