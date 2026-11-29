"""Profile writer + mine CLI tests (B2-2, design §7).

Covers: §7 schema conformance, byte-identical re-run (NFR-1, body hash with
the header wall-clock normalized), Q2 ruling (unstable-but-calibrated is
ranked but NOT pushed to anomalies_for_backlog), the honest homogeneous-
corpse verdict (zero-pass is valid, not an error), ranked ordering (stable
first, |effect_r| desc), quarantine records on the profile, and the end-to-
end CLI path (TFT -> profile + registry, contract drift fails loudly).
"""

import json
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import calibration as CAL  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import mining as M  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402
from rsi_v2 import profile as PROF  # noqa: E402
from rsi_v2 import tft as TFT  # noqa: E402

from tests.unit.rsi_v2.test_tft import _hand_built_run, _synth_row  # noqa: E402
from tests.unit.rsi_v2.test_mining import _header, _pooled_cohort  # noqa: E402


SEED = 20261124


def _rows_with_effect(n: int = 120) -> list[dict]:
    """A cohort with a planted loser on rsi_state=oversold so calibration
    has something to pass (strong effect). Oversold pairs land on BOTH days
    (H1 and H2) with same-sign means -> stable -> pushable under Q2."""
    from tests.unit.rsi_v2.test_mining import _row
    rows = []
    for i in range(n):
        oversold = (i % 4) < 2
        rows.append(_row(i, "dc-rsi@IS", "dc-rsi", 8,
                         -1.0 if oversold else 0.2,
                         value_overrides={"rsi14_state":
                                          "oversold" if oversold else "neutral"},
                         entry_day=6 + (i % 2)))
    return rows


def _pipeline(rows: list[dict], tmp_path: Path, *, seed: int = SEED,
              n_perm: int = 400, family: str = "dc-rsi",
              tft_dir: Path | None = None, out_dir: Path | None = None):
    """Full M2 pipeline on hand rows (header file written like a real table).
    ``tft_dir``/``out_dir`` default inside ``tmp_path``; byte-identity tests
    share the tft_dir and vary only the out dir (paths live in the body)."""
    tft_dir = tft_dir or (tmp_path / "tft")
    out_dir = out_dir or (tmp_path / "out")
    header = _header([f"{family}@IS"])
    tft_dir.mkdir(parents=True, exist_ok=True)
    A.write_json_atomic(tft_dir / "tft_header.json", header)
    A.write_checksum_sidecar(tft_dir / "tft_header.json")
    mined = M.aggregate(rows, header)
    cohort_rows = {family: rows}
    cal = CAL.run_fixture(mined["splits"], cohort_rows, seed=seed,
                          n_perm=n_perm)
    units = P.discovery_units(rows, header, cohort_mode="family-pool")
    reg = P.empty_registry()
    hashes = {}
    for u in units:
        rec = P.record_discovery(reg, u, "batch-test")
        hashes[u["cohort"]] = rec["record_sha256"]
    config = {"cohort_mode": "family-pool", "cohort_min_trades": 100,
              "split_min_trades": 30, "n_permutations": n_perm,
              "exact_max_space": 100_000, "alpha_familywise": 0.05,
              "seed": seed, "split_axes": list(M.AXIS_VALUE_FIELD)}
    batch = CAL.batch_id(tft_header_sha256="test", config=config, seed=seed,
                         code_commit="test")
    path = PROF.write(out_dir=out_dir, batch=batch,
                      code_commit="test", tft_dir=tft_dir, tft_header=header,
                      config=config, mining_out=mined,
                      calibration_out=cal, discovery_units=units,
                      registry_record_hashes=hashes)
    return PROF.read_profile(path), cal, mined


# ---------------------------------------------------------------------------
# schema conformance (§7)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def profile_mod(tmp_path_factory):
    root = tmp_path_factory.mktemp("profile")
    prof, cal, mined = _pipeline(_rows_with_effect(), root)
    return prof, cal, mined, root


def test_profile_schema_conformance(profile_mod):
    prof, _cal, _mined, _root = profile_mod
    for key in ("schema", "batch_id", "created_utc", "code_commit", "tft",
                "config", "coverage", "feature_coverage_report",
                "discovery_units", "splits", "ranked_losers",
                "ranked_survivors", "anomalies_for_backlog", "quarantined",
                "below_minimum", "homogeneous_corpse"):
        assert key in prof, f"§7 key missing: {key}"
    assert prof["schema"] == PROF.PROFILE_SCHEMA
    assert prof["coverage"]["coverage_pct"] is None
    assert "b0-pending" in prof["coverage"]["basis"]
    split = prof["splits"][0]
    for key in ("split_id", "cohort", "feature_group", "value", "direction",
                "n", "n_h1", "n_h2", "mean_r", "mean_r_gross", "median_r",
                "effect_r", "win_rate", "mfe_r_median", "mae_r_median",
                "h1_h2_flag", "h1_mean_r", "h2_mean_r", "t_stat", "p_raw",
                "p_exact", "p_familywise", "calibration", "provenance"):
        assert key in split, f"split record missing: {key}"
    prov = split["provenance"]
    for key in ("cells", "batch_id", "discovery_span_refs",
                "partition_record_sha256"):
        assert key in prov


def test_profile_ranking_stable_first_then_effect_desc(profile_mod):
    prof, _cal, _mined, _root = profile_mod
    by_sid = {s["split_id"]: s for s in prof["splits"]}
    for list_name in ("ranked_losers", "ranked_survivors"):
        ids = prof[list_name]
        assert all(by_sid[i]["calibration"] == "PASS" for i in ids)
        keys = [(0 if by_sid[i]["h1_h2_flag"] == "stable" else 1,
                 -abs(by_sid[i]["effect_r"])) for i in ids]
        assert keys == sorted(keys)


def test_planted_loser_ranked_and_pushed_with_provenance(profile_mod):
    prof, _cal, _mined, _root = profile_mod
    oversold = [s for s in prof["splits"]
                if s["feature_group"] == "rsi_state" and s["value"] == "oversold"
                and s["direction"] == "below"]
    assert oversold and oversold[0]["calibration"] == "PASS"
    sid = oversold[0]["split_id"]
    assert sid in prof["ranked_losers"]
    anomaly = next(a for a in prof["anomalies_for_backlog"] if a["split_id"] == sid)
    assert anomaly["tuple"]["direction"] == "loser"
    assert anomaly["tuple"]["feature_predicates"] == [
        {"feature": "rsi_state", "op": "==", "value": "oversold"}]
    assert anomaly["tuple"]["population"]["cohort_mode"] == "family-pool"
    assert anomaly["tuple"]["population"]["family"] == "dc-rsi"


def test_anomaly_payload_carries_registry_hash(profile_mod):
    prof, _cal, _mined, _root = profile_mod
    for s in prof["splits"]:
        assert s["provenance"]["partition_record_sha256"], \
            "every split cites its discovery registry record hash"


# ---------------------------------------------------------------------------
# byte-identical re-run (NFR-1)
# ---------------------------------------------------------------------------
def test_byte_identical_rerun(tmp_path):
    rows = _rows_with_effect()
    shared_tft = tmp_path / "tft"  # same input table dir; only out dirs differ
    p1, _c1, _m1 = _pipeline(rows, tmp_path / "run1", tft_dir=shared_tft,
                             out_dir=tmp_path / "run1" / "out")
    p2, _c2, _m2 = _pipeline(rows, tmp_path / "run2", tft_dir=shared_tft,
                             out_dir=tmp_path / "run2" / "out")
    assert PROF.body_digest(p1) == PROF.body_digest(p2)
    raw1 = (tmp_path / "run1" / "out").glob("profile-*.json").__next__().read_bytes()
    raw2 = (tmp_path / "run2" / "out").glob("profile-*.json").__next__().read_bytes()
    assert raw1 == raw2, "identical inputs must produce identical artifact bytes"


def test_sidecar_written(tmp_path):
    _prof, _cal, _mined = _pipeline(_rows_with_effect(), tmp_path)
    artifacts = list((tmp_path / "out").glob("profile-*.json"))
    assert len(artifacts) == 1
    assert artifacts[0].with_suffix(".json.sha256").exists()


# ---------------------------------------------------------------------------
# Q2 ruling + honest reports
# ---------------------------------------------------------------------------
def test_unstable_calibrated_split_ranked_but_not_pushed(tmp_path):
    """Q2: an unstable-but-calibration-passing split appears in ranked lists
    but NEVER in anomalies_for_backlog."""
    # oversold rows: -1.0 in H1 (day 6) and +0.5 in H2 (day 7) -> unstable;
    # the effect vs complement stays large so calibration passes.
    from tests.unit.rsi_v2.test_mining import _row
    rows = []
    for i in range(120):
        h1 = i < 60
        oversold = (i % 2 == 0)
        r = (-1.0 if (oversold and h1) else (0.5 if oversold else 0.2))
        rows.append(_row(i, "dc-rsi@IS", "dc-rsi", 8, r,
                         value_overrides={"rsi14_state":
                                          "oversold" if oversold else "neutral"},
                         entry_day=6 if h1 else 7))
    prof, cal, _mined = _pipeline(rows, tmp_path)
    unstable = [s for s in prof["splits"] if s["h1_h2_flag"] == "unstable"
                and s["calibration"] == "PASS"]
    assert unstable, "fixture must produce an unstable-but-passing split"
    unstable_ids = {s["split_id"] for s in unstable}
    ranked = set(prof["ranked_losers"]) | set(prof["ranked_survivors"])
    assert unstable_ids & ranked, "unstable-but-passing must still be RANKED"
    pushed = {a["split_id"] for a in prof["anomalies_for_backlog"]}
    assert not (unstable_ids & pushed), \
        "Q2: unstable-but-calibrated must NOT be pushed to the backlog"


def test_homogeneous_corpse_when_zero_pass(tmp_path):
    """Zero-pass is a VALID outcome: the honest corpse verdict, exit 0."""
    import random
    rng = random.Random(99)
    rows = _rows_with_effect()
    # flatten every outcome to pure noise -> nothing survives max-T
    for i, r in enumerate(rows):
        r["outcome_r"] = rng.gauss(0, 0.05)
        r["outcome_r_gross"] = r["outcome_r"]
    prof, _cal, _mined = _pipeline(rows, tmp_path, seed=5, n_perm=200)
    corpse = prof["homogeneous_corpse"]
    assert corpse is not None
    assert corpse["verdict"] == "corpse pile too homogeneous"
    assert corpse["n_passing"] == 0
    assert corpse["n_splits_enumerated"] == len(prof["splits"])
    assert prof["ranked_losers"] == [] and prof["ranked_survivors"] == []
    assert prof["anomalies_for_backlog"] == []


def test_quarantined_carry_split_id_and_batch(tmp_path):
    import random
    rng = random.Random(7)
    rows = _rows_with_effect()
    for i, r in enumerate(rows):
        r["outcome_r"] = rng.gauss(0, 0.05)
        r["outcome_r_gross"] = r["outcome_r"]
    prof, _cal, _mined = _pipeline(rows, tmp_path, seed=3, n_perm=200)
    assert prof["quarantined"], "noise batch must quarantine"
    for q in prof["quarantined"]:
        assert q["split_id"] and q["batch_id"] and "familywise p=" in q["reason"]


# ---------------------------------------------------------------------------
# end-to-end CLI (TFT file -> profile + registry)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def cli_tft(tmp_path_factory):
    """A real TFT file (hand-built verified run, 120 rows, planted effect)."""
    root = tmp_path_factory.mktemp("cli")
    rows = []
    from tests.unit.rsi_v2.test_mining import _row
    for i in range(120):
        oversold = (i % 2 == 0)
        r = (-1.0 if oversold else 0.2)
        row = _row(i, "dc-rsi@IS", "dc-rsi", 8, r,
                   value_overrides={"rsi14_state":
                                    "oversold" if oversold else "neutral"})
        # match the hand-built run's trades schema (pre-TFT tag)
        row["schema"] = "rsi_v2_trades_v1"
        rows.append(row)
    _hand_built_run(root / "run", "dc-rsi@IS", rows)
    TFT.build_tft(run_dir=root / "run", out_dir=root / "tft", repo_root=REPO,
                  b0_manifest_path=None)
    return root


def test_cli_end_to_end(cli_tft, tmp_path):
    from rsi_v2 import mine
    out_dir = tmp_path / "prof"
    rc = mine.main(["--tft-dir", str(cli_tft / "tft"),
                    "--out-dir", str(out_dir),
                    "--registry", str(tmp_path / "reg.json"),
                    "--n-permutations", "1000", "--code-commit", "test",
                    "--seed", "77"])
    assert rc == 0
    profiles = list(out_dir.glob("profile-*.json"))
    assert len(profiles) == 1
    prof = PROF.read_profile(profiles[0])
    assert prof["splits"], "CLI profile must carry splits"
    # registry recorded the discovery span + verified on reload
    reg = P.load_registry(tmp_path / "reg.json")
    assert reg["records"], "CLI must record discovery spans in the registry"
    # sidecar verifies
    A.verify_json_artifact(profiles[0], expected_schema=PROF.PROFILE_SCHEMA)


def test_cli_refuses_drifted_table(cli_tft, tmp_path):
    from rsi_v2 import mine
    drifted = tmp_path / "tft_drifted"
    shutil.copytree(cli_tft / "tft", drifted)
    rows_path = drifted / C.TFT_ROWS_NAME
    text = rows_path.read_text(encoding="utf-8")
    rows_path.write_text(text.replace('"tft_trade_v1"', '"tft_trade_v9"', 1),
                         encoding="utf-8")
    with pytest.raises(C.TftContractError):
        mine.main(["--tft-dir", str(drifted), "--out-dir", str(tmp_path / "o"),
                   "--registry", str(tmp_path / "reg2.json"),
                   "--n-permutations", "1000", "--code-commit", "test"])


def test_cli_zero_pass_is_exit_zero(cli_tft, tmp_path):
    """Homogeneous corpse: valid outcome, exit code 0 (design §9 row 3)."""
    from rsi_v2 import mine
    # noise the planted effect away by rewriting rows through the builder is
    # invasive; instead use an absurd alpha? no — use pure noise via a
    # second hand-built run.
    root = tmp_path / "noise_run"
    import random
    rng = random.Random(20261124)
    rows = []
    from tests.unit.rsi_v2.test_mining import _row
    for i in range(120):
        r = round(rng.gauss(0, 0.05), 6)
        # kz-adx@IS is an RSI2-10 anchor cell (the fail-closed B0 gate
        # refuses non-anchor cells without a manifest — by design)
        row = _row(i, "kz-adx@IS", "kz-adx", 8, r)
        row["schema"] = "rsi_v2_trades_v1"
        rows.append(row)
    _hand_built_run(root, "kz-adx@IS", rows)
    TFT.build_tft(run_dir=root, out_dir=tmp_path / "noise_tft", repo_root=REPO,
                  b0_manifest_path=None)
    rc = mine.main(["--tft-dir", str(tmp_path / "noise_tft"),
                    "--out-dir", str(tmp_path / "noise_prof"),
                    "--registry", str(tmp_path / "reg3.json"),
                    "--n-permutations", "1000", "--code-commit", "test",
                    "--seed", "5"])
    assert rc == 0
    prof = PROF.read_profile(next((tmp_path / "noise_prof").glob("profile-*.json")))
    assert prof["homogeneous_corpse"] is not None
