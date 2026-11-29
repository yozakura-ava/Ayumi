"""Findings-ledger v2 dedicated tests (B2-3, design §8; RSI2-6).

Schema conformance of the v2 record, additive append-only behavior, foreign
record refusal on read, and the Q8 surface (default v1 path constant).
"""

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import ledger_v2 as L2  # noqa: E402


def test_schema_constant_and_default_v1_path():
    assert L2.LEDGER_V2_SCHEMA == "ayumi-findings-ledger-v2-record-v1"
    assert L2.V1_DEFAULT_PATH == "data/rsi/findings-ledger.json"  # Q8 ruling


def test_foreign_record_schema_refused_on_read(tmp_path):
    store = tmp_path / "ledger.jsonl"
    store.write_text(json.dumps({"schema": "some-other-schema"}) + "\n")
    with pytest.raises(L2.LedgerError, match="foreign record schema"):
        L2.read_ledger(store)


def test_verdicts_append_additively(tmp_path):
    kw = dict(store_path=tmp_path / "l.jsonl", source_class="OWNER",
              novelty_id="n1", partition_record_ref="p1", v1_path=None)
    L2.record_verdict("h1", "CONFIRMED", ["x"], **kw)
    L2.record_verdict("h2", "REFUTED", [], **kw)
    recs = L2.read_ledger(kw["store_path"])
    assert [r["hypothesis_id"] for r in recs] == ["h1", "h2"]
    assert (tmp_path / "l.jsonl.sha256").exists()


def test_verdict_requires_nonempty(tmp_path):
    with pytest.raises(L2.LedgerError, match="non-empty"):
        L2.record_verdict("h1", "", [], v1_path=None,
                          store_path=tmp_path / "l.jsonl",
                          source_class="MINED", novelty_id="n",
                          partition_record_ref="p")


def test_v1_list_shaped_file_supported(tmp_path):
    v1 = tmp_path / "v1.json"
    v1.write_text(json.dumps([{"novelty_id": "n9", "next_retest": "2027-01-01"}]))
    rec = L2.record_verdict("h1", "INCONCLUSIVE", [], v1_path=v1,
                            store_path=tmp_path / "l.jsonl",
                            source_class="EXTERNAL", novelty_id="n9",
                            partition_record_ref="p")
    assert rec["retest_clock"] == "2027-01-01"
