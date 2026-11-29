"""Filter-lab consumer conformance (B3-1; RSI2-4 exit-gate family, lab side).

RSI2-4: "Contract versioned (tft_trade_v1); consumer-compatibility tests for
both consumers (mining job, filter lab) are a B1 exit gate." The mining half
exists (test_contract_mining_consumer.py); THIS file is the filter-lab half —
a NEW file, ``contract.py`` itself untouched. The lab binds to the contract
exactly like the mining consumer: reads ONLY through
``contract.open_tft``/``iter_rows``, honors the per-cohort exclusion report
BEFORE candidate enumeration (RSI2-16 conforming-consumer duty), and fails
LOUDLY on contract drift.

Also structural (design §2/§5): the B3 modules never parse the TFT files
themselves (no schema bypass), and the selection/conversion firewall holds —
``filterlab`` and ``conversion`` never import each other (stacks cross as
plain data).
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import filterlab as FL  # noqa: E402

from tests.unit.rsi_v2.test_filterlab import _build_tft, _lab_rows  # noqa: E402
from tests.unit.rsi_v2.test_tft import _synth_row  # noqa: E402


@pytest.fixture(scope="module")
def lab_tft(tmp_path_factory) -> Path:
    """A real tft_trade_v1 table built from the layered lab fixture rows."""
    root = tmp_path_factory.mktemp("filterlab_consumer")
    tft_dir, _header = _build_tft(root, _lab_rows())
    return tft_dir


def _read(tft_dir: Path):
    header = C.open_tft(tft_dir)
    rows = list(C.iter_rows(tft_dir))
    return header, rows


# ---------------------------------------------------------------------------
# contract-strict reads (RSI2-4)
# ---------------------------------------------------------------------------
def test_filterlab_consumes_table_through_contract(lab_tft):
    header, rows = _read(lab_tft)
    assert header["tft_schema"] == C.TFT_SCHEMA
    assert all(r["schema"] == C.TFT_SCHEMA for r in rows)
    population = FL.discovery_population(rows, {
        "schema": "ayumi-partition-registry-v1", "records": [{
            "batch_id": "b", "cohort": "zz", "cohort_mode": "family-pool",
            "span": ["2024-09-09T02:15:00+00:00", "2024-09-09T08:45:00+00:00"],
            "boundary_ts": "2024-09-09T05:15:00+00:00", "n": 120,
            "cells": [{"cell": "zz@IS", "window": "IS", "n": 120, "n_h1": 60,
                       "n_h2": 60,
                       "span": ["2024-09-09T02:15:00+00:00",
                                "2024-09-09T08:45:00+00:00"],
                       "boundary_ts": "2024-09-09T05:15:00+00:00",
                       "trades_sha256": "unit", "gate_source": "unit"}]}]},
        ["zz"])
    assert len(population) == 120


def test_header_schema_drift_fails_the_lab_loudly(lab_tft):
    drifted = lab_tft.parent / "tft_drifted_header"
    drifted.mkdir()
    for name in (C.TFT_HEADER_NAME, C.TFT_ROWS_NAME):
        (drifted / name).write_bytes((lab_tft / name).read_bytes())
    header_path = drifted / C.TFT_HEADER_NAME
    text = header_path.read_text(encoding="utf-8")
    header_path.write_text(text.replace('"ayumi-tft-header-v1"', '"ayumi-tft-header-v2"', 1),
                           encoding="utf-8")
    with pytest.raises(C.TftContractError, match="ayumi-tft-header-v1"):
        C.open_tft(drifted)


def test_row_schema_drift_fails_the_lab_loudly(lab_tft):
    drifted = lab_tft.parent / "tft_drifted_rows"
    drifted.mkdir()
    for name in (C.TFT_HEADER_NAME, C.TFT_ROWS_NAME):
        (drifted / name).write_bytes((lab_tft / name).read_bytes())
    rows_path = drifted / C.TFT_ROWS_NAME
    text = rows_path.read_text(encoding="utf-8")
    rows_path.write_text(text.replace('"schema": "tft_trade_v1"',
                                      '"schema": "tft_trade_v2"', 1),
                         encoding="utf-8")
    with pytest.raises(C.TftContractError, match="tft_trade_v1"):
        list(C.iter_rows(drifted))


def test_dropped_required_field_fails_the_lab_loudly(lab_tft):
    _header, rows = _read(lab_tft)
    del rows[5]["outcome_r"]
    with pytest.raises(C.TftContractError, match="missing fields"):
        C.validate_row(rows[5])


def test_bad_provenance_grammar_fails_the_lab_loudly(lab_tft):
    _header, rows = _read(lab_tft)
    rows[7]["provenance"]["session"] = "banana"
    with pytest.raises(C.TftContractError, match="RSI2-16 grammar"):
        C.validate_row(rows[7])


def test_blocked_feature_carrying_value_fails_the_lab_loudly(lab_tft):
    _header, rows = _read(lab_tft)
    rows[9]["features"]["spread_percentile"] = 0.5  # carry-blocked never proxies
    with pytest.raises(C.TftContractError, match="carry-blocked"):
        C.validate_row(rows[9])


# ---------------------------------------------------------------------------
# exclusion-report consultation (RSI2-16 conforming-consumer duty)
# ---------------------------------------------------------------------------
def test_exclusion_report_drives_candidate_enumeration(lab_tft):
    header, rows = _read(lab_tft)
    population = rows  # span checks are selection's concern; this is enumeration
    candidates, adm = FL.candidate_universe(population, header, [])
    excluded = C.excluded_features(header, "zz@IS")
    assert "spread_percentile" in excluded
    assert adm["excluded_axes"] == excluded
    for axis in excluded:
        assert not any(c["feature"] == axis for c in candidates), \
            f"excluded axis {axis} must contribute no predicates (contract duty)"
    available = adm["candidate_axes_available"]
    assert "entry_hour" in available and "spread_percentile" not in available


def test_synthetic_coverage_gap_excludes_axis_for_candidates(tmp_path_factory):
    """A 30% blocked rsi_state cohort (<80% coverage) contributes no
    rsi_state predicates — same policy as mining, one contract."""
    root = tmp_path_factory.mktemp("filterlab_gap")
    rows = []
    for i in range(40):
        gaps = ("rsi_state",) if i % 10 in (0, 1, 2) else ()
        rows.append(_synth_row(i, "zz@IS", gap_groups=gaps))
    tft_dir, header = _build_tft(root, rows)
    header2, rows2 = _read(tft_dir)
    assert header2["coverage"]["zz@IS"]["rsi_state"] == pytest.approx(0.7)
    candidates, adm = FL.candidate_universe(rows2, header2, [])
    assert "rsi_state" in adm["excluded_axes"]
    assert not any(c["feature"] == "rsi_state" for c in candidates)


# ---------------------------------------------------------------------------
# structural firewall (design §2 dependency rule + §5 asymmetry)
# ---------------------------------------------------------------------------
def _module_source(name: str) -> str:
    import rsi_v2  # noqa: F401  (package init)
    path = Path(rsi_v2.__file__).parent / name
    return path.read_text(encoding="utf-8")


B3_MODULES = ("filterlab.py", "eligibility.py", "conversion.py",
              "conversion_ledger.py", "convert.py")


def test_b3_modules_have_no_direct_tft_file_access():
    """TFT file names live ONLY in contract.py (and builder tft.py) — the B3
    consumers must never parse the JSONL themselves (no schema bypass).
    Modules land across m1..m3; absent files are skipped."""
    for mod in B3_MODULES:
        try:
            src = _module_source(mod)
        except FileNotFoundError:
            continue  # later milestone — checked automatically once present
        assert "tft_trade_v1.jsonl" not in src, \
            f"{mod} references the rows file directly — schema bypass"
        assert "tft_header.json" not in src, \
            f"{mod} opens the header directly — schema bypass"


def test_filterlab_conversion_firewall():
    """Design §5: filterlab and conversion never import each other; stacks
    cross the selection/conversion firewall as plain data."""
    src_lab = _module_source("filterlab.py")
    assert "import conversion" not in src_lab
    assert "from rsi_v2.conversion" not in src_lab
    try:
        src_conv = _module_source("conversion.py")
    except FileNotFoundError:
        return  # conversion.py lands in m2 — the reverse direction is checked there
    assert "import filterlab" not in src_conv
    assert "from rsi_v2.filterlab" not in src_conv
