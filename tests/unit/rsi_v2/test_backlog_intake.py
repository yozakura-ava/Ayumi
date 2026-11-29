"""Backlog v2 intake + findings-ledger v2 tests (B2-3, design §8; RSI2-6/14).

Covers the EXACT validation-chain order (each step fail-loud, named), the
Q3/Q4/Q5 rulings (evaluation source classes, tuple canonicalization,
over-quota refusal with report), the quarantine + reask discipline (AC6
red-side: a calibration-failing tuple can NEVER silently enter the backlog),
cycle quotas (<=30% source class / <=30% factor family / <=3 shared factor),
and the ledger v2 verdict write-back (RSI2-6 field set, additive over v1,
retest clock preserved verbatim).
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import backlog_intake as BI  # noqa: E402
from rsi_v2 import ledger_v2 as L2  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402


FUTURE_EVAL = ["2030-01-01T00:00:00+00:00", "2030-02-01T00:00:00+00:00"]
PAST_EVAL = ["2024-09-06T00:10:00+00:00", "2024-09-06T00:20:00+00:00"]


# ---------------------------------------------------------------------------
# fixtures: a registry with one recorded discovery span (2024-09-06 day)
# ---------------------------------------------------------------------------
@pytest.fixture()
def registry() -> dict:
    reg = P.empty_registry()
    body = {"batch_id": "batch-1", "cohort": "dc-rsi",
            "cohort_mode": "family-pool",
            "span": ["2024-09-06T00:00:00+00:00", "2024-09-06T12:00:00+00:00"],
            "boundary_ts": "2024-09-06T06:00:00+00:00", "n": 120,
            "cells": [{"cell": "dc-rsi@IS", "window": "IS",
                       "span": ["2024-09-06T00:00:00+00:00",
                                "2024-09-06T12:00:00+00:00"],
                       "n": 120, "n_h1": 60, "n_h2": 60,
                       "boundary_ts": "2024-09-06T06:00:00+00:00",
                       "trades_sha256": "sha", "gate_source": "g"}]}
    body["record_sha256"] = P._hash_record(body)
    reg["records"].append(body)
    return reg


def _payload(**over) -> dict:
    p = {
        "schema": BI.BACKLOG_SCHEMA,
        "proposed_by": "tsubaki",
        "cycle_id": "cycle-007",
        "source_class": "MINED",
        "tuple": {
            "feature_predicates": [{"feature": "rsi_state", "op": "==",
                                    "value": "oversold"}],
            "direction": "loser",
            "population": {"family": "dc-rsi", "cohort_mode": "family-pool"},
        },
        "consensus_prior": {
            "why_here": "oversold entries lose R on the dc-rsi family "
                        "(mined effect -1.2R, stable across halves)",
            "why_now": "fresh batch 2026-11-24; effect age < 1 cycle",
            "citations": ["profile-batch.json#splits"],
        },
        "partitions": {
            "discovery": {"span_refs": ["dc-rsi"]},
            "registration": {"frozen_gates": {
                "rr_floor_hash": "rr0", "config_hash": "cfg0",
                "population_lock": "pop0"}},
            "evaluation": [{"window": FUTURE_EVAL,
                            "cells_or_source": "fresh-live",
                            "source_class": "live-emitted",
                            "disjointness_proof_ref": "registry-scan-2030"}],
        },
        "provenance": {"mining_batch_id": "batch-1", "split_id": "s1",
                       "p_familywise": 0.004},
        "new_evidence": None,
        "preregistration": {
            "hypothesis_statement": "dc-rsi oversold entries lose >= 0.10R "
                                    "vs complement on the evaluation partition",
            "test_plan_ref": "B3 filter lab plan",
            "minimum_effect_r": 0.10,
        },
    }
    p.update(over)
    return p


# ---------------------------------------------------------------------------
# chain: happy path + each refusal named
# ---------------------------------------------------------------------------
def test_register_happy_path_appends_record_and_index(registry, tmp_path):
    store = tmp_path / "backlog_v2"
    rec = BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    assert rec["status"] == "registered"
    assert len(rec["hypothesis_id"]) == 16 and len(rec["novelty_id"]) == 16
    assert rec["intake_ts_utc"] and rec["partition_sha256"]
    assert rec["quota_state_at_intake"]["cycle"] == "cycle-007"
    on_disk = BI.load_hypotheses(store)
    assert len(on_disk) == 1 and on_disk[0]["hypothesis_id"] == rec["hypothesis_id"]
    idx = json.loads((store / "novelty_index.json").read_text())
    assert idx["tuples"][rec["novelty_id"]]["status"] == "registered"
    assert (store / "hypotheses.jsonl.sha256").exists()


def test_chain_step1_bad_schema_refused(registry, tmp_path):
    with pytest.raises(BI.IntakeError, match=r"\[1 schema\]"):
        BI.register_hypothesis(_payload(schema="v1-old"), store_dir=tmp_path,
                               registry=registry)


def test_chain_step1_missing_field_refused(registry, tmp_path):
    bad = _payload()
    del bad["cycle_id"]
    with pytest.raises(BI.IntakeError, match=r"\[1 schema\] missing required"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_chain_step2_bad_source_class_refused(registry, tmp_path):
    with pytest.raises(BI.IntakeError, match=r"\[2 source class\]"):
        BI.register_hypothesis(_payload(source_class="GUT-FEELING"),
                               store_dir=tmp_path, registry=registry)


def test_chain_step3_non_novel_refused(registry, tmp_path):
    store = tmp_path
    BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    with pytest.raises(BI.IntakeError, match=r"\[3 novelty\].*non-novel"):
        BI.register_hypothesis(_payload(), store_dir=store, registry=registry)


def test_novelty_canonicalization_q4_sorted_predicates(registry, tmp_path):
    """Q4: predicate ORDER is canonicalized — a re-ordered (same) tuple is
    NOT novel; a different predicate IS."""
    store = tmp_path
    BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    reordered = _payload()
    reordered["tuple"]["feature_predicates"] = list(
        reversed(reordered["tuple"]["feature_predicates"]))
    with pytest.raises(BI.IntakeError, match="non-novel"):
        BI.register_hypothesis(reordered, store_dir=store, registry=registry)


def test_chain_step4_empty_consensus_prior_refused(registry, tmp_path):
    bad = _payload()
    bad["consensus_prior"]["why_now"] = "  "
    with pytest.raises(BI.IntakeError, match=r"\[4 consensus prior\]"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_chain_step5_discovery_ref_unresolved_refused(registry, tmp_path):
    bad = _payload()
    bad["partitions"]["discovery"]["span_refs"] = ["ghost-cohort"]
    with pytest.raises(BI.IntakeError, match=r"\[5 partitions\].*ghost-cohort"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_chain_step5_evaluation_overlap_refused_names_span(registry, tmp_path):
    """§9 failure 5: evaluation intersecting ANY registry span is refused,
    naming the span (fail-loud)."""
    bad = _payload()
    bad["partitions"]["evaluation"][0]["window"] = PAST_EVAL
    with pytest.raises(BI.IntakeError, match=r"\[5 partitions\].*dc-rsi"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_chain_step5_approximate_evaluation_source_refused_q3(registry, tmp_path):
    """Q3 ruling: B0-approximate cells may NEVER serve as evaluation."""
    bad = _payload()
    bad["partitions"]["evaluation"][0]["source_class"] = "b0-approximate"
    with pytest.raises(BI.IntakeError, match="approximate"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_quota_percent_floor_constant_drives_cap(registry, tmp_path):
    """F2 pin: the <=30%% percent gates carry the QUOTA_PERCENT_FLOOR=3 cap
    (a rigid 30%% vacuously refuses every registration in a small cycle).
    The floor constant is the single source of truth for the cap floor."""
    assert BI.QUOTA_PERCENT_FLOOR == 3
    # with a 2-registration cycle the rigid percentage would cap at 0 —
    # the floor is what lets the happy path exist at all
    assert int(0.30 * 2) < BI.QUOTA_PERCENT_FLOOR
    store = tmp_path
    r1 = BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    assert r1["status"] == "registered"  # 1/1 only passes BECAUSE of the floor


def test_chain_step6_over_quota_refused_with_report_q5(registry, tmp_path):
    """Q5: over-quota REFUSES with the quota report (which gate, counts).
    Hits the RSI2-14 shared-factor cap (<=3 per predicate feature per cycle):
    3 MINED rsi_state hypotheses fill the feature cap; the 4th (different
    source class + family so the earlier gates pass) is refused on the
    FEATURE gate — the report names the gate and the count."""
    store = tmp_path
    for i in range(3):
        p = _payload(cycle_id="c1")
        p["tuple"]["feature_predicates"] = [
            {"feature": "rsi_state", "op": "==", "value": f"v{i}"}]
        BI.register_hypothesis(p, store_dir=store, registry=registry)
    fourth = _payload(cycle_id="c1", source_class="ADVERSARIAL")
    fourth["tuple"]["feature_predicates"] = [
        {"feature": "rsi_state", "op": "==", "value": "v4"}]
    fourth["tuple"]["population"] = {"family": "kz-adx",
                                     "cohort_mode": "family-pool"}
    fourth["consensus_prior"]["why_here"] = "adversarial mirror of the mined loser"
    with pytest.raises(BI.IntakeError, match=r"\[6 quotas\].*rsi_state.*4"):
        BI.register_hypothesis(fourth, store_dir=store, registry=registry)


def test_chain_step6_family_quota_refusal(registry, tmp_path):
    """<=30% one factor family: 4 dc-rsi-family hypotheses in one cycle
    refuse on the FAMILY gate (the 4th carries a different feature + source
    class so the earlier gates would pass)."""
    store = tmp_path
    features = ("rsi_state", "adx", "streak")
    for i, feat in enumerate(features):
        p = _payload(cycle_id="c2")
        p["tuple"]["feature_predicates"] = [
            {"feature": feat, "op": "==", "value": "x"}]
        BI.register_hypothesis(p, store_dir=store, registry=registry)
    fourth = _payload(cycle_id="c2", source_class="ADVERSARIAL")
    fourth["tuple"]["feature_predicates"] = [
        {"feature": "session", "op": "==", "value": "asia"}]
    fourth["tuple"]["population"] = {"family": "dc-rsi",
                                     "cohort_mode": "family-pool"}
    fourth["consensus_prior"]["why_here"] = "adversarial session lens"
    with pytest.raises(BI.IntakeError, match=r"\[6 quotas\].*dc-rsi"):
        BI.register_hypothesis(fourth, store_dir=store, registry=registry)


def test_chain_step7_below_effect_floor_refused(registry, tmp_path):
    bad = _payload()
    bad["preregistration"]["minimum_effect_r"] = 0.05
    with pytest.raises(BI.IntakeError, match=r"\[7 pre-registration\].*0.05"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


def test_chain_step7_missing_frozen_gate_refused(registry, tmp_path):
    bad = _payload()
    del bad["partitions"]["registration"]["frozen_gates"]["population_lock"]
    with pytest.raises(BI.IntakeError, match=r"\[5 partitions\].*population_lock"):
        BI.register_hypothesis(bad, store_dir=tmp_path, registry=registry)


# ---------------------------------------------------------------------------
# quarantine + reask discipline (AC6 red-side)
# ---------------------------------------------------------------------------
def test_quarantined_tuple_never_silently_enters_backlog(registry, tmp_path):
    """AC6: quarantine a tuple; registration is then REFUSED (loud) — the
    calibration-failing split can never silently enter the backlog; with a
    recorded new_evidence block it may re-enter (reask discipline)."""
    store = tmp_path
    ref = json.dumps(BI.canonical_tuple(_payload()), sort_keys=True)
    q = BI.quarantine(ref, reason="familywise p=0.23 >= 0.05",
                      evidence_ref="profile-batch.json#quarantined",
                      store_dir=store)
    assert q["novelty_id"]
    with pytest.raises(BI.IntakeError, match=r"\[3 novelty\].*quarantined"):
        BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    # reask: WITH recorded new evidence the quarantined tuple re-enters
    rec = BI.register_hypothesis(
        _payload(new_evidence={"kind": "fresh-batch",
                               "ref": "profile-batch2.json"}), store_dir=store,
        registry=registry)
    assert rec["reask"]["prior_quarantine_ref"]
    assert BI.load_quarantines(store)[0]["reason"].startswith("familywise")


def test_partition_hash_freezes_the_partition_block(registry, tmp_path):
    """partition_sha256 is the content hash of the frozen partition block,
    and the block embeds the discovery REGISTRY record hashes (the §4
    immutability tie: a later registry mutation breaks this hash — loudly,
    per test_partitions)."""
    store = tmp_path
    r1 = BI.register_hypothesis(_payload(), store_dir=store, registry=registry)
    import hashlib
    expected = hashlib.sha256(json.dumps(
        r1["partition_block"], sort_keys=True).encode("utf-8")).hexdigest()
    assert r1["partition_sha256"] == expected
    block = r1["partition_block"]
    assert block["discovery"]["registry_record_sha256s"]["dc-rsi"] == \
        registry["records"][0]["record_sha256"]
    # a DIFFERENT hypothesis with different partitions hashes differently
    altered = _payload(cycle_id="cycle-008")
    altered["tuple"] = {"feature_predicates": [
        {"feature": "adx", "op": "==", "value": "up"}],
        "direction": "loser",
        "population": {"family": "dc-rsi", "cohort_mode": "family-pool"}}
    altered["partitions"]["evaluation"][0]["window"] = [
        "2031-01-01T00:00:00+00:00", "2031-02-01T00:00:00+00:00"]
    r2 = BI.register_hypothesis(altered, store_dir=store, registry=registry)
    assert r1["partition_sha256"] != r2["partition_sha256"]


# ---------------------------------------------------------------------------
# ledger v2 (RSI2-6 fields, additive over v1, retest clock preserved)
# ---------------------------------------------------------------------------
def _ledger_kwargs(tmp_path):
    return dict(store_path=tmp_path / "findings-ledger-v2.jsonl",
                source_class="MINED", novelty_id="nid1234",
                partition_record_ref="partition-sha-abc")


def test_verdict_write_back_carries_rsi2_6_fields(tmp_path):
    rec = L2.record_verdict("hyp1", "REFUTED", ["a.json"], v1_path=None,
                            conversion_links=["b3:conv-1"],
                            quarantine_refs=["q1"], **_ledger_kwargs(tmp_path))
    for field in L2.REQUIRED_V2_FIELDS:
        assert field in rec
    assert rec["verdict"] == "REFUTED"
    assert rec["conversion_links"] == ["b3:conv-1"]
    assert rec["retest_clock_source"] == "new"
    on_disk = L2.read_ledger(tmp_path / "findings-ledger-v2.jsonl")
    assert len(on_disk) == 1


def test_retest_clock_preserved_across_verdicts(tmp_path):
    kw = _ledger_kwargs(tmp_path)
    L2.record_verdict("hyp1", "INCONCLUSIVE", [], v1_path=None, **kw)
    second = L2.record_verdict("hyp1", "CONFIRMED", ["a.json"], v1_path=None,
                               **kw)
    first = L2.read_ledger(kw["store_path"])[0]
    assert second["retest_clock"] == first["retest_clock"]  # NEVER reset
    assert second["retest_clock_source"] == "preserved"


def test_v1_retest_clock_carried_verbatim_and_v1_never_written(tmp_path):
    """Q8: v1 at data/rsi/findings-ledger.json is Ava-owned — read-only."""
    v1 = tmp_path / "findings-ledger.json"
    v1.write_text(json.dumps({"findings": [
        {"id": "f-26", "novelty_id": "nid1234", "retest_clock": "2026-12-08"}]}))
    before = v1.read_bytes()
    rec = L2.record_verdict("hyp1", "PROMOTED", [], v1_path=v1,
                            **_ledger_kwargs(tmp_path))
    assert rec["retest_clock"] == "2026-12-08"  # preserved VERBATIM
    assert rec["retest_clock_source"] == "v1"
    assert v1.read_bytes() == before, "v1 ledger must never be written"


def test_v1_garbage_is_loud(tmp_path):
    v1 = tmp_path / "findings-ledger.json"
    v1.write_text("{not json")
    with pytest.raises(L2.LedgerError, match="not valid JSON"):
        L2.record_verdict("hyp1", "REFUTED", [], v1_path=v1,
                          **_ledger_kwargs(tmp_path))


# ---------------------------------------------------------------------------
# e2e: mined profile anomaly -> intake (the §8 push path)
# ---------------------------------------------------------------------------
def test_profile_anomaly_seeds_intake_payload(registry, tmp_path):
    store = tmp_path / "backlog_v2"
    anomaly = {
        "split_id": "abc123",
        "tuple": {"feature_predicates": [
            {"feature": "rsi_state", "op": "==", "value": "oversold"}],
            "direction": "loser",
            "population": {"family": "dc-rsi", "cohort_mode": "family-pool"}},
        "provenance_ref": "abc123",
    }
    payload = _payload(tuple=anomaly["tuple"])
    payload["provenance"]["split_id"] = anomaly["provenance_ref"]
    rec = BI.register_hypothesis(payload, store_dir=store, registry=registry)
    assert rec["status"] == "registered"
    assert rec["payload"]["provenance"]["split_id"] == "abc123"
