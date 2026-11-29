"""B3 eligibility lock (m2 of card 0be893a9): creation, Q9 closed windows,
mid-cycle mutation HALTs, artifact tampering, registry growth, duplicate and
empty-population refusals (design §6, §11 red-side proofs)."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import eligibility as E  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402

from tests.unit.rsi_v2.test_filterlab import (  # noqa: E402
    _build_tft_multi,
    _hypothesis,
    _hypothesis_payload,
    _lab_rows,
    _registered,
    _registry,
)

LOCK_NOW = datetime(2025, 1, 20, 12, 0, 0, tzinfo=timezone.utc)
EVAL_WINDOW = ["2025-01-01T00:00:00+00:00", "2025-02-01T00:00:00+00:00"]


def _eval_row(i, cell, *, hour, outcome, session="london",
              entry="2025-01-10T02:15:00+00:00"):
    from tests.unit.rsi_v2.test_tft import _synth_row

    row = _synth_row(1000 + i, cell)
    row["features"]["entry_hour_utc"] = hour
    row["features"]["session"] = session
    row["outcome_r"] = outcome
    row["outcome_r_gross"] = outcome
    row["entry_ts"] = entry
    row["exit_ts"] = entry.replace("T02:15", "T02:45").replace("T08:15", "T08:45")
    return row


def _full_rows():
    """Discovery rows (2024-09, registered) + evaluation rows (2025-01,
    live-emitted class, family zz, window inside EVAL_WINDOW)."""
    rows = _lab_rows()
    i = 0
    for _ in range(30):
        rows.append(_eval_row(i, "zz@live-A", hour=2, outcome=-0.6,
                              entry="2025-01-10T02:15:00+00:00"))
        i += 1
    for _ in range(30):
        rows.append(_eval_row(i, "zz@live-A", hour=8, outcome=0.5,
                              entry="2025-01-11T08:15:00+00:00"))
        i += 1
    return rows


def _make_lock(tmp_path, rows=None, hypothesis=None, *, now=LOCK_NOW,
               cells=("zz@live-A",)):
    rows = _full_rows() if rows is None else rows
    discovery = [r for r in rows if r["cell_id"] == "zz@IS"]
    eval_rows = [r for r in rows if r["cell_id"] != "zz@IS"]
    tft_dir, _header = _build_tft_multi(
        tmp_path, {"zz@IS": discovery,
                   **({} if not eval_rows else {_cell_of(eval_rows): eval_rows})})
    _reg, reg_path = _registry(discovery, C.open_tft(tft_dir), tmp_path)
    hypothesis = hypothesis or _hypothesis(rows_for_eval=EVAL_WINDOW,
                                           cells=cells)
    lock, lock_path = E.create_lock(
        tft_dir=tft_dir, hypothesis=hypothesis, registry_path=reg_path,
        out_dir=tmp_path, cycle_id="2026-11-25", code_commit="unit-commit",
        rr_floor_hash="unit-floor-hash", now=now)
    return {"tft_dir": tft_dir, "registry_path": reg_path,
            "hypothesis": hypothesis, "lock": lock, "lock_path": lock_path,
            "rows": rows}


def _cell_of(rows):
    return sorted({r["cell_id"] for r in rows})[0]


# ---------------------------------------------------------------------------
# creation + exact lock schema (§6)
# ---------------------------------------------------------------------------
def test_lock_creation_schema_and_verify(tmp_path):
    s = _make_lock(tmp_path)
    lock = s["lock"]
    assert lock["schema"] == E.LOCK_SCHEMA == "ayumi-eligibility-lock-v1"
    assert lock["cycle_id"] == "2026-11-25"
    assert lock["code_commit"] == "unit-commit"
    assert lock["rr_floor_hash"] == "unit-floor-hash"
    assert lock["status"] == "locked"
    assert set(lock) == {
        "schema", "cycle_id", "hypothesis_id", "locked_at_utc", "code_commit",
        "population", "evaluation_sources", "registry_sha256_at_lock",
        "rr_floor_hash", "members", "population_sha256", "status"}
    (cell_rec,) = lock["members"].values()
    assert set(cell_rec) == {"n", "trade_ids_sha256", "outcomes_sha256"}
    assert lock["members"]["zz@live-A"]["n"] == 60
    assert s["lock_path"].exists()
    assert s["lock_path"].with_name(s["lock_path"].name + ".sha256").exists()
    # re-verification passes on unchanged data and returns the population rows
    rows = E.verify_lock(lock, tft_dir=s["tft_dir"],
                         registry_path=s["registry_path"])
    assert len(rows) == 60


def test_evaluation_window_closed_at_lock_time(tmp_path):
    """Q9: the stored window's upper bound IS the lock time, even though the
    registered evaluation window reached 2025-02-01."""
    s = _make_lock(tmp_path)
    (src,) = s["lock"]["evaluation_sources"]
    assert src["window"][0] == EVAL_WINDOW[0]
    assert src["window"][1] == "2025-01-20T12:00:00+00:00"
    assert src["source_class"] == "live-emitted"  # Q3 class recorded
    # rows dated after the lock, inside the ORIGINAL window, are excluded
    rows = s["rows"] + [_eval_row(90, "zz@live-A", hour=8, outcome=9.9,
                                  entry="2025-01-25T08:15:00+00:00")]
    discovery = [r for r in rows if r["cell_id"] == "zz@IS"]
    later = [r for r in rows if r["cell_id"] != "zz@IS"]
    tft_dir2, _h = _build_tft_multi(tmp_path / "later",
                                    {"zz@IS": discovery, "zz@live-A": later})
    rows_kept = E.population_rows(
        list(C.iter_rows(tft_dir2)), s["lock"]["evaluation_sources"],
        s["lock"]["population"])
    assert len(rows_kept) == 60  # the 2025-01-25 arrival is next cycle's growth


def test_lock_is_append_only_duplicate_refused(tmp_path):
    s = _make_lock(tmp_path)
    with pytest.raises(E.EligibilityLockError, match="re-locking is re-baselining") \
            as exc:
        E.create_lock(tft_dir=s["tft_dir"], hypothesis=s["hypothesis"],
                      registry_path=s["registry_path"], out_dir=tmp_path,
                      cycle_id="2026-11-25", code_commit="unit-commit",
                      rr_floor_hash="unit-floor-hash", now=LOCK_NOW)
    assert exc.value.phase == "duplicate-lock"


# ---------------------------------------------------------------------------
# mid-cycle mutations → EligibilityLockError (§6 step 1; Q9 backdated arrival)
# ---------------------------------------------------------------------------
def _append_row(tft_dir: Path, row: dict) -> None:
    rows_path = tft_dir / C.TFT_ROWS_NAME
    with rows_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _clone_row(rows, i, *, trade_id, entry_ts, outcome):
    import copy

    row = copy.deepcopy(rows[i])
    row["schema"] = "tft_trade_v1"  # TFT rows are retagged by the builder
    row["trade_id"] = trade_id
    row["entry_ts"] = entry_ts
    row["exit_ts"] = entry_ts.replace("T02:15", "T02:45")
    row["outcome_r"] = outcome
    row["outcome_r_gross"] = outcome
    return row


def test_backdated_arrival_inside_window_halts(tmp_path):
    """Q9 CLARIFICATION: a backdated arrival INSIDE the locked window is a
    lock violation → HALT (frozen-evidence mutation)."""
    s = _make_lock(tmp_path)
    eval_idx = next(i for i, r in enumerate(s["rows"])
                    if r["cell_id"] == "zz@live-A")
    clone = _clone_row(s["rows"], eval_idx, trade_id="zz@live-A/backdated",
                       entry_ts="2025-01-12T02:15:00+00:00", outcome=-0.6)
    assert clone["cell_id"] == "zz@live-A"
    _append_row(s["tft_dir"], clone)
    with pytest.raises(E.EligibilityLockError, match="zz@live-A") as exc:
        E.verify_lock(s["lock"], tft_dir=s["tft_dir"],
                      registry_path=s["registry_path"])
    assert exc.value.phase == "re-derive"


def test_post_lock_arrival_outside_window_is_next_cycle_growth(tmp_path):
    """Q9: post-lock arrivals are STRUCTURALLY OUTSIDE the closed window —
    verify passes, no violation."""
    s = _make_lock(tmp_path)
    clone = _clone_row(s["rows"], 0, trade_id="zz@live-A/fresh-arrival",
                       entry_ts="2025-01-22T08:15:00+00:00", outcome=0.5)
    _append_row(s["tft_dir"], clone)
    rows = E.verify_lock(s["lock"], tft_dir=s["tft_dir"],
                         registry_path=s["registry_path"])
    assert len(rows) == 60


def test_deletion_and_outcome_mutation_halts(tmp_path):
    s = _make_lock(tmp_path)
    rows_path = s["tft_dir"] / C.TFT_ROWS_NAME
    lines = [ln for ln in rows_path.read_text(encoding="utf-8").splitlines() if ln]
    # delete one locked trade
    kept = [ln for ln in lines if '"zz@live-A/t001000"' not in ln]
    assert len(kept) == len(lines) - 1
    rows_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    with pytest.raises(E.EligibilityLockError, match="membership digest changed"):
        E.verify_lock(s["lock"], tft_dir=s["tft_dir"],
                      registry_path=s["registry_path"])
    # restore, then mutate ONE outcome (identity same, outcome digest breaks)
    mutated = []
    done = False
    for ln in lines:
        if not done and '"outcome_r": -0.6,' in ln:
            mutated.append(ln.replace('"outcome_r": -0.6,', '"outcome_r": 9.9,', 1))
            done = True
        else:
            mutated.append(ln)
    assert done
    rows_path.write_text("\n".join(mutated) + "\n", encoding="utf-8")
    with pytest.raises(E.EligibilityLockError, match="outcomes digest changed"):
        E.verify_lock(s["lock"], tft_dir=s["tft_dir"],
                      registry_path=s["registry_path"])


# ---------------------------------------------------------------------------
# lock-artifact tampering → EligibilityLockError (§6 step 2)
# ---------------------------------------------------------------------------
def test_tampered_lock_artifact_halts(tmp_path):
    s = _make_lock(tmp_path)
    raw = json.loads(s["lock_path"].read_text(encoding="utf-8"))
    raw["members"]["zz@live-A"]["n"] = 59  # edited after locking
    s["lock_path"].write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")
    with pytest.raises(E.EligibilityLockError, match="integrity") as exc:
        E.load_lock(s["lock_path"])
    assert exc.value.phase == "lock-artifact"
    # a byte edit that also fixes the sidecar still trips the internal digest
    import hashlib

    blob = (json.dumps(raw, indent=2, sort_keys=True) + "\n").encode("utf-8")
    s["lock_path"].write_bytes(blob)
    s["lock_path"].with_name(s["lock_path"].name + ".sha256").write_text(
        hashlib.sha256(blob).hexdigest() + "  " + s["lock_path"].name + "\n",
        encoding="utf-8")
    with pytest.raises(E.EligibilityLockError, match="edited after locking"):
        E.load_lock(s["lock_path"])


# ---------------------------------------------------------------------------
# registry growth into the locked window → EligibilityLockError (§6 step 3)
# ---------------------------------------------------------------------------
def test_registry_growth_into_window_halts(tmp_path):
    s = _make_lock(tmp_path)
    reg = json.loads(Path(s["registry_path"]).read_text(encoding="utf-8"))
    intruder = {
        "batch_id": "late-batch", "cohort": "zz", "cohort_mode": "family-pool",
        "span": ["2025-01-05T00:00:00+00:00", "2025-01-15T00:00:00+00:00"],
        "boundary_ts": "2025-01-10T00:00:00+00:00", "n": 5,
        "cells": [{"cell": "zz@live-A", "window": "live",
                   "span": ["2025-01-05T00:00:00+00:00",
                            "2025-01-15T00:00:00+00:00"],
                   "n": 5, "n_h1": 3, "n_h2": 2,
                   "boundary_ts": "2025-01-10T00:00:00+00:00",
                   "trades_sha256": "x", "gate_source": "x"}],
    }
    body = {k: intruder[k] for k in ("batch_id", "cohort", "cohort_mode",
                                     "span", "boundary_ts", "n", "cells")}
    import hashlib as _h

    intruder["record_sha256"] = _h.sha256(
        json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()
    reg["records"].append(intruder)
    Path(s["registry_path"]).write_text(
        json.dumps(reg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(E.EligibilityLockError, match="registry grew") as exc:
        E.verify_lock(s["lock"], tft_dir=s["tft_dir"],
                      registry_path=s["registry_path"])
    assert exc.value.phase == "registry-growth"
    assert "late-batch" in str(exc.value)


# ---------------------------------------------------------------------------
# creation-time refusals (§6 / failure 2)
# ---------------------------------------------------------------------------
def test_no_population_lock_refused(tmp_path):
    rows = _full_rows()
    hypothesis = _hypothesis(rows_for_eval=["2026-01-01T00:00:00+00:00",
                                            "2026-02-01T00:00:00+00:00"])
    with pytest.raises(E.EligibilityLockError) as exc:
        _make_lock(tmp_path, rows=rows, hypothesis=hypothesis)
    # both refusal classes carry the same phase: a window entirely after the
    # lock (Q9 close) or a window holding no rows (failure 2) — never silent
    assert exc.value.phase == "no-population"


def test_window_entirely_after_lock_refused(tmp_path):
    rows = _full_rows()
    hypothesis = _hypothesis(rows_for_eval=["2025-06-01T00:00:00+00:00",
                                            "2025-07-01T00:00:00+00:00"])
    with pytest.raises(E.EligibilityLockError) as exc:
        _make_lock(tmp_path, rows=rows, hypothesis=hypothesis)
    assert exc.value.phase == "no-population"


def test_unresolved_span_ref_lock_refused(tmp_path):
    rows = _full_rows()
    discovery = [r for r in rows if r["cell_id"] == "zz@IS"]
    tft_dir, _header = _build_tft_multi(tmp_path, {"zz@IS": discovery})
    _reg, reg_path = _registry(discovery, C.open_tft(tft_dir), tmp_path)
    hypothesis = _hypothesis(span_refs=["ghost-cohort"])
    with pytest.raises(E.EligibilityLockError, match="ghost-cohort") as exc:
        E.create_lock(tft_dir=tft_dir, hypothesis=hypothesis,
                      registry_path=reg_path, out_dir=tmp_path,
                      cycle_id="2026-11-25", code_commit="unit-commit",
                      rr_floor_hash="unit-floor-hash", now=LOCK_NOW)
    assert exc.value.phase == "span-ref"


def test_approximate_source_class_refused_at_lock(tmp_path):
    rows = _full_rows()
    payload = _hypothesis_payload(
        feature_predicates=[{"feature": "entry_hour", "op": "==", "value": 2}],
        span_refs=["zz"],
        evaluation=[{"source_class": "b0-approximate", "window": EVAL_WINDOW}],
    )
    hypothesis = _registered(payload)
    discovery = [r for r in rows if r["cell_id"] == "zz@IS"]
    tft_dir, _header = _build_tft_multi(tmp_path, {"zz@IS": discovery})
    _reg, reg_path = _registry(discovery, C.open_tft(tft_dir), tmp_path)
    with pytest.raises(P.PartitionError, match="b0-approximate"):
        E.create_lock(tft_dir=tft_dir, hypothesis=hypothesis,
                      registry_path=reg_path, out_dir=tmp_path,
                      cycle_id="2026-11-25", code_commit="unit-commit",
                      rr_floor_hash="unit-floor-hash", now=LOCK_NOW)


def test_evaluation_window_overlapping_registry_refused_at_lock(tmp_path):
    """A registered window overlapping a discovery span is refused at lock
    (naming the span) — evaluation never overlaps mining."""
    rows = _full_rows()
    hypothesis = _hypothesis(rows_for_eval=["2024-09-09T00:00:00+00:00",
                                            "2024-09-10T00:00:00+00:00"])
    with pytest.raises(E.EligibilityLockError, match="intersects recorded") as exc:
        _make_lock(tmp_path, rows=rows, hypothesis=hypothesis)
    assert exc.value.phase == "lock-creation"
