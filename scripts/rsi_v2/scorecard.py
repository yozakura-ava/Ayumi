"""B5-1 progression scorecard emitter (RSI2-9 scorecard half + RSI2-16).

Per-cycle auto-emitted artifact (``ayumi-scorecard-v1``), written at cycle
completion by the additive hook in ``convert.run_cycle`` (B5-2 completes the
meta-test half, card 22edd02c). Every RSI2-9 field is present on every
artifact; data that does not exist is reported as an explicit
``{"status": "insufficient", "reason": ...}`` block — NEVER a blank field
(slice-table contract). Blocks:

* ``cells`` — qualifiers/100 cells; denominator = all cells tested that
  cycle. The per-cycle factory cell-floor report arrives with B6 runner
  integration; until then the block is honestly insufficient — a
  conversion-lock cell count would publish a WRONG denominator (v1's
  "cells tested" means factory-tested cells, not lock-referenced cells).
* ``corpse_coverage`` — RSI2-2 formula: exactly-replayable / enumerated,
  read from the B0 coverage manifest; the ratio is recomputed from counts
  and the manifest's recorded pct is carried alongside for drift
  disclosure.
* ``conversions`` — reads the B3 conversion ledger THROUGH
  ``conversion_ledger.mortality_tally`` VERBATIM: all-attempts denominator
  INCLUDING INERT and HALT rows (Rin r1 F1 on 0be893a9). A present ledger
  with zero rows is an honest zero-attempt cycle (ok, mortality null +
  note); an ABSENT ledger is insufficient.
* ``findings_promoted`` — findings-ledger v2 verdicts
  (``STABLE-CONFIRMED``); cycle attribution runs via ``conversion_links``
  matching this cycle's B3 ledger row ids (store-wide total carried
  alongside; attribution note states the basis).
* ``compute_spent`` — cycle counters from the run summary (evaluation
  reads, hypotheses processed, conversion attempts); wall-clock metering
  is an explicit insufficient sub-row until B6 emits it.
* ``meta_test`` — B5-2 (card 22edd02c): equal-budget arm accounting across
  MINED vs prior-source hypotheses (shortfalls RECORDED, never silent),
  survival endpoint (passes pre-registered floors at FIRST evaluation),
  decision statistic (MINED survival rate − prior survival rate) with the
  Newcombe hybrid-score 95% CI (AVA ruling at dispatch: method 10 of
  Newcombe 1998, Wilson score-based, two-sided, no continuity correction),
  and the N=3 THESIS-NOT-SUPPORTED trigger (STRICT: CI upper < 0; upper ==
  0 is not a flag). Numbers are reported every cycle; the block needs
  per-hypothesis first-evaluation floor records via ``meta_test_records``
  (not yet emitted by the cycle path — runner wiring arrives with B6), so
  production emissions carry the explicit insufficient block until then.
* ``cohort_denominators`` — RSI2-16: every cohort referenced by this
  cycle's B3 ledger rows states its feature-coverage basis, consulted
  through the B1 TFT contract (the header coverage report is the ONLY
  admissible source; features below the 0.80 floor are listed as excluded
  — reported, never silent).

Determinism (B2/B3 convention): the artifact body is env-free and
reproducible — derived refs (``manifest_ref``) are carried repo-relative
when the manifest lives under REPO_ROOT — the wall clock lives ONLY in the
``generated_at_utc`` header field, and ``scorecard_id`` is the sha256[:16]
of the canonical card excluding the header timestamp and the derived
identity fields — identical inputs reproduce identical ids and
byte-identical bodies with the header normalized. Writes are atomic + sha256 sidecar (B1 artifact helpers).

Corruption policy: ABSENT inputs produce insufficient blocks; PRESENT-but-
foreign schema or undecodable data raises (fail-loud). The convert.py hook
catches, warns on stderr, and never changes the cycle's own result.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import conversion_ledger as CL  # noqa: E402
from rsi_v2 import ledger_v2  # noqa: E402
from rsi_v2 import metatest as MT  # noqa: E402

SCORECARD_SCHEMA = "ayumi-scorecard-v1"
COVERAGE_MANIFEST_SCHEMA = "rsi2-b0-coverage-manifest-v1"
#: default B0 coverage manifest location (repo-relative), overridable per call.
COVERAGE_MANIFEST_DEFAULT = Path("data/bqes2/rsi2-b0/coverage-manifest.json")
#: repo root anchor — family convention (anchor_regression.py:33,
#: emission.py:49, mine.py:27 REPO, replay.py:36); ``scripts/`` is parents[1].
REPO_ROOT = Path(__file__).resolve().parents[2]
#: RSI2-9 promotion marker (v1.0.0: "findings promoted to STABLE-CONFIRMED").
PROMOTED_VERDICT = "STABLE-CONFIRMED"
#: RSI2-16 cohort feature-coverage floor (single source: the B1 contract).
COVERAGE_FLOOR = C.COVERAGE_FLOOR

#: every block the schema promises — enforced defensively on build.
BLOCKS = ("cells", "corpse_coverage", "conversions", "findings_promoted",
          "compute_spent", "meta_test", "cohort_denominators")

_CELLS_DENOMINATOR_NOTE = "all cells tested this cycle (RSI2-9 denominator)"
_MORTALITY_NOTE = ("all attempts INCLUDING INERT and HALT rows "
                   "(B3 all-attempts semantics; Rin r1 F1 on 0be893a9)")

# intrabar ambiguity band (report-only; card 93b3ef3a)
#: When one bar touches both the stop and the target, which fired first is
#: unknown; the production simulator books the worst case (``sl_first`` at the
#: stop price). The band reports how firm the booked expectancy is under the
#: two admissible resolutions. REPORT ONLY: nothing that reads a verdict may
#: change behaviour because of the band.
_CELL_EXPECTANCY_NOTE = (
    "intrabar ambiguity band (card 93b3ef3a): point = booked expectancy; "
    "floor keeps every sl_first booking as booked (stop-first, the "
    "production worst case); ceiling re-books every sl_first booking "
    "target-first at the trade's target result (target R gross minus the "
    "trade's booked cost in R). UNDECIDED when the verdict sign flips "
    "inside the band (floor < 0 < ceiling; floor == 0 is not a flip). "
    "Report only: no gate, threshold or promotion rule reads this.")


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insufficient(reason: str) -> dict[str, Any]:
    return {"status": "insufficient", "reason": reason}


def scorecard_id(card: dict[str, Any]) -> str:
    """sha256[:16] of the canonical card (header wall clock + derived ids out)."""
    body = {k: v for k, v in card.items()
            if k not in ("scorecard_id", "scorecard_ref", "generated_at_utc")}
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


# ---------------------------------------------------------------------------
# blocks
# ---------------------------------------------------------------------------
def _booked_r(row: dict[str, Any]) -> tuple[float, float | None] | None:
    """(net, gross) booked R of one trade row (emission and TFT field names)."""
    net = None
    for key in ("realised_r", "outcome_r"):
        if row.get(key) is not None:
            net = float(row[key])
            break
    if net is None:
        return None
    gross = None
    for key in ("realised_r_gross", "outcome_r_gross"):
        if row.get(key) is not None:
            gross = float(row[key])
            break
    return net, gross


def _target_first_r(row: dict[str, Any], booked: tuple[float, float | None]) -> float | None:
    """Net R the trade would have booked had the TARGET fired first.

    Explicit ``target_r`` override wins; otherwise derived from the row's
    prices (target distance over stop distance, direction-signed, gross) minus
    the trade's own booked cost in R so the ceiling stays costed like the
    point. None when the row carries no prices (or a zero stop distance) —
    the caller keeps the booked value and counts it unrebooked, never guesses.
    """
    if row.get("target_r") is not None:
        return float(row["target_r"])
    entry = row.get("entry_price", row.get("entry"))
    sl = row.get("sl_price", row.get("sl"))
    tp = row.get("tp_price", row.get("tp"))
    if entry is None or sl is None or tp is None:
        return None
    entry, sl, tp = float(entry), float(sl), float(tp)
    side = row.get("side", row.get("direction"))
    if side in (1, "1", "long", "buy"):
        dirn = 1.0
    elif side in (-1, "-1", "short", "sell"):
        dirn = -1.0
    else:
        dirn = 1.0 if tp > entry else -1.0  # untagged row: infer from geometry
    sl_dist = abs(entry - sl)
    if sl_dist <= 0:
        return None
    net, gross = booked
    cost_r = (gross - net) if gross is not None else 0.0
    return (tp - entry) * dirn / sl_dist - cost_r


def ambiguity_band(rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Pure intrabar ambiguity band over one trade set's booked results.

    Point = the booked expectancy. Floor = the same trades with every
    ``sl_first`` booking kept as booked (the stop first — the production
    worst case, so floor equals point on consistently booked data; see the
    card postmortem for the rule-31(b) reconciliation). Ceiling = the same
    trades with every ``sl_first`` booking re-booked target-first at the
    trade's target result. Zero ``sl_first`` bookings: a zero-width band
    (floor = point = ceiling). A verdict whose sign flips between floor and
    ceiling (floor < 0 < ceiling; floor == 0 is not a flip) is labelled
    ``UNDECIDED``. Report only.
    """
    if not rows:
        return _insufficient(
            "no per-trade rows for this trade set — no band is computable "
            "over an empty set")
    nets: list[float] = []
    ceiling_terms: list[float] = []
    n_sl_first = 0
    n_unrebooked = 0
    for row in rows:
        booked = _booked_r(row)
        if booked is None:
            return _insufficient(
                f"row {row.get('trade_id', '<unnamed>')!r} carries no booked r "
                "(realised_r/outcome_r) — refusing to guess")
        nets.append(booked[0])
        if row.get("exit_reason") == "sl_first":
            n_sl_first += 1
            target_r = _target_first_r(row, booked)
            if target_r is None:
                n_unrebooked += 1
                target_r = booked[0]  # keep booked; never guess a target
            ceiling_terms.append(target_r)
        else:
            ceiling_terms.append(booked[0])
    n = len(nets)
    point = sum(nets) / n
    ceiling = sum(ceiling_terms) / n
    floor = point  # sl_first bookings kept as booked (stop-first)
    note = _CELL_EXPECTANCY_NOTE
    if n_unrebooked:
        # AC5 (rework r1): the ceiling is PARTIAL when any sl_first booking
        # could not be re-booked — name the count, never imply completeness.
        note = (f"ceiling PARTIAL: {n_unrebooked} of {n_sl_first} sl_first "
                "booking(s) could not be re-booked target-first and keep "
                "their booked value. " + note)
    return {
        "status": "ok",
        "n_trades": n,
        "n_sl_first": n_sl_first,
        "n_sl_first_unrebooked": n_unrebooked,
        "expectancy_floor_r": round(floor, 6),
        "expectancy_point_r": round(point, 6),
        "expectancy_ceiling_r": round(ceiling, 6),
        "band_width_r": round(ceiling - floor, 6),
        "zero_width": n_sl_first == 0,
        "verdict": "UNDECIDED" if floor < 0 < ceiling else "DECIDED",
        "basis_note": note,
    }


def cells_expectancy_rows(
        tft_rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """One ambiguity-band row per cell_id present in the per-trade rows."""
    by_cell: dict[str, list[dict[str, Any]]] = {}
    for row in tft_rows or []:
        cid = row.get("cell_id")
        if isinstance(cid, str):
            by_cell.setdefault(cid, []).append(row)
    out: list[dict[str, Any]] = []
    for cid in sorted(by_cell):
        band = ambiguity_band(by_cell[cid])
        entry: dict[str, Any] = {"cell_id": cid}
        entry.update(band)
        out.append(entry)
    return out


def _cells_block(cells_report: dict[str, Any] | None,
                 tft_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """qualifiers/100 cells; denominator = all cells tested that cycle.

    ``tft_rows`` (optional, card 93b3ef3a) adds ``cells_expectancy``: one
    intrabar ambiguity-band row per cell, report-only, beside the cell
    denominators. Absent rows leave the sub-block explicitly insufficient.
    """
    if not isinstance(cells_report, dict) or not cells_report.get("cells_tested"):
        return {
            "status": "insufficient",
            "reason": ("no per-cycle cell-test record supplied — the factory "
                       "cell floor report arrives with B6 runner integration"),
            "cells_tested": None,
            "qualifiers": None,
            "qualifiers_per_100": None,
            "denominator_note": _CELLS_DENOMINATOR_NOTE,
            "cells_expectancy": _cells_expectancy_subblock(tft_rows),
        }
    tested = int(cells_report["cells_tested"])
    qualifiers = int(cells_report.get("qualifiers") or 0)
    if tested <= 0 or qualifiers < 0 or qualifiers > tested:
        raise ValueError(
            f"cells_report invalid: cells_tested={tested} qualifiers={qualifiers} "
            "(need 0 <= qualifiers <= cells_tested, cells_tested > 0)")
    return {
        "status": "ok",
        "cells_tested": tested,
        "qualifiers": qualifiers,
        "qualifiers_per_100": round(qualifiers / tested * 100, 6),
        "denominator_note": _CELLS_DENOMINATOR_NOTE,
        "source": cells_report.get("source", "per-cycle cell floor report"),
        "cells_expectancy": _cells_expectancy_subblock(tft_rows),
    }


def _cells_expectancy_subblock(
        tft_rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Per-cell intrabar ambiguity band rows, report-only (card 93b3ef3a)."""
    rows = cells_expectancy_rows(tft_rows) if tft_rows else []
    if not rows:
        return _insufficient(
            "no per-trade rows available to this scorecard — per-cell "
            "intrabar ambiguity bands are not computable")
    return {"status": "ok", "rows": rows,
            "basis_note": _CELL_EXPECTANCY_NOTE}


def _corpse_coverage_block(summary: dict[str, Any] | None,
                           manifest_ref: str | None) -> dict[str, Any]:
    """RSI2-2: coverage % = exactly-replayable cells / enumerated cells."""
    if summary is None:
        return {
            "status": "insufficient",
            "reason": (f"B0 coverage manifest not available"
                       f"{f' at {manifest_ref}' if manifest_ref else ''} — "
                       "corpse-coverage denominator unknown"),
            "enumerated_cells": None,
            "exactly_replayable": None,
            "coverage_ratio": None,
            "coverage_pct": None,
            "formula_note": "exactly-replayable / enumerated (RSI2-2)",
        }
    for key in ("enumerated", "exactly_replayable"):
        if key not in summary:
            raise ValueError(
                f"B0 coverage manifest summary missing required count {key!r}")
    enumerated = int(summary["enumerated"])
    exact = int(summary["exactly_replayable"])
    if enumerated <= 0:
        raise ValueError(
            f"B0 coverage manifest enumerates {enumerated} cells — refusing to "
            "publish a coverage ratio over an empty enumeration")
    if exact < 0 or exact > enumerated:
        raise ValueError(
            f"B0 coverage manifest inconsistent: exactly_replayable={exact} "
            f"> enumerated={enumerated}")
    pct = round(exact / enumerated * 100, 6)
    recorded = summary.get("coverage_pct")
    block: dict[str, Any] = {
        "status": "ok",
        "enumerated_cells": enumerated,
        "exactly_replayable": exact,
        "approximate": (int(summary["approximate"])
                        if summary.get("approximate") is not None else None),
        "lost": (int(summary["lost"])
                 if summary.get("lost") is not None else None),
        "coverage_ratio": round(exact / enumerated, 6),
        "coverage_pct": pct,
        "formula_note": "exactly-replayable / enumerated (RSI2-2)",
        "manifest_ref": manifest_ref,
    }
    if recorded is not None:
        block["manifest_recorded_pct"] = round(float(recorded), 6)
        block["manifest_agreement"] = round(float(recorded), 6) == pct
    return block


def _conversions_block(ledger_rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Reads the B3 ledger exactly: mortality_tally semantics, verbatim."""
    if ledger_rows is None:
        return {
            "status": "insufficient",
            "reason": ("no conversion ledger for this cycle — no B3 cycle run "
                       "recorded at the expected ledger path"),
            "attempts": None,
            "converted": None,
            "not_converted": None,
            "inert": None,
            "halted": None,
            "mortality": None,
            "clause_failure_histogram": None,
            "denominator_note": _MORTALITY_NOTE,
        }
    tally = dict(CL.mortality_tally(ledger_rows))
    tally["status"] = "ok"
    tally["denominator_note"] = _MORTALITY_NOTE
    source_classes: dict[str, int] = {}
    for row in ledger_rows:
        cls = row.get("source_class")
        if cls is not None:
            source_classes[cls] = source_classes.get(cls, 0) + 1
    tally["source_class_attempts"] = dict(sorted(source_classes.items()))
    if not ledger_rows:
        tally["empty_cycle_note"] = ("honest zero-attempt cycle: mortality is "
                                     "undefined and carried as null, not blank")
    return tally


def _findings_block(findings_records: list[dict[str, Any]] | None,
                    cycle_row_ids: set[str]) -> dict[str, Any]:
    if findings_records is None:
        return {
            "status": "insufficient",
            "reason": ("findings-ledger v2 store not available — no verdict "
                       "write-back has been recorded yet"),
            "promoted_this_cycle": None,
            "store_total_stable_confirmed": None,
        }
    promoted_this_cycle = 0
    store_total = 0
    for rec in findings_records:
        if rec.get("verdict") != PROMOTED_VERDICT:
            continue
        store_total += 1
        links = set(rec.get("conversion_links") or [])
        if links & cycle_row_ids:
            promoted_this_cycle += 1
    return {
        "status": "ok",
        "promoted_this_cycle": promoted_this_cycle,
        "store_total_stable_confirmed": store_total,
        "cycle_row_ids_considered": len(cycle_row_ids),
        "attribution_note": ("cycle attribution via conversion_links matching "
                             "this cycle's B3 ledger row ids; promotions from "
                             "other paths count in the store total only"),
    }


def _compute_block(evaluation_reads: int | None,
                   hypotheses_processed: int | None,
                   attempts: int | None) -> dict[str, Any]:
    if evaluation_reads is None and hypotheses_processed is None:
        return _insufficient(
            "no run-summary counters supplied (standalone emission outside a "
            "cycle run)")
    return {
        "status": "ok",
        "evaluation_reads": evaluation_reads,
        "hypotheses_processed": hypotheses_processed,
        "conversion_attempts": attempts,
        "compute_seconds": {
            "status": "insufficient",
            "reason": ("wall-clock compute metering is not emitted by the B3 "
                       "cycle path; arrives with B6 runner integration"),
        },
    }


def _cohort_cells(ledger_rows: list[dict[str, Any]] | None) -> list[str]:
    cells: set[str] = set()
    for row in ledger_rows or []:
        for src in (row.get("evaluation_partition") or []):
            if isinstance(src, dict):
                cells.update(c for c in (src.get("cells") or [])
                             if isinstance(c, str))
    return sorted(cells)


def _cohort_block(tft_header: dict[str, Any] | None,
                  ledger_rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    referenced = _cohort_cells(ledger_rows)
    if tft_header is None:
        return {
            "status": "insufficient",
            "reason": ("tft_trade_v1 header not available to consult — the "
                       "feature-coverage basis (RSI2-16) is unknown"),
            "coverage_floor": COVERAGE_FLOOR,
            "referenced_cohorts": referenced,
            "cohorts": [],
        }
    cohorts: list[dict[str, Any]] = []
    for cell in referenced:
        try:
            coverage = C.cohort_coverage(tft_header, cell)
            excluded = C.excluded_features(tft_header, cell)
        except C.TftContractError as exc:
            cohorts.append({"cohort": cell, "status": "insufficient",
                            "reason": str(exc)})
            continue
        cohorts.append({
            "cohort": cell,
            "status": "ok",
            "feature_coverage": {k: float(v)
                                 for k, v in sorted(coverage.items())},
            "excluded_features": list(excluded),
            "note": (f"features below {COVERAGE_FLOOR:.2f} coverage are "
                     "excluded from mining for this cohort (RSI2-16)"),
        })
    return {
        "status": "ok",
        "coverage_floor": COVERAGE_FLOOR,
        "basis_note": ("feature-coverage basis per cohort from the "
                       "tft_trade_v1 header coverage report — the only "
                       "admissible source (RSI2-16)"),
        "referenced_cohorts": referenced,
        "cohorts": cohorts,
    }


# ---------------------------------------------------------------------------
# build + write + emit
# ---------------------------------------------------------------------------
def build_scorecard(*, cycle_id: str, run_id: str, code_commit: str,
                    ledger_rows: list[dict[str, Any]] | None,
                    coverage_summary: dict[str, Any] | None = None,
                    coverage_manifest_ref: str | None = None,
                    findings_records: list[dict[str, Any]] | None = None,
                    cells_report: dict[str, Any] | None = None,
                    tft_header: dict[str, Any] | None = None,
                    tft_rows: list[dict[str, Any]] | None = None,
                    evaluation_reads: int | None = None,
                    hypotheses_processed: int | None = None,
                    meta_test_records: list[dict[str, Any]] | None = None,
                    meta_test_cycle_number: int | None = None,
                    now: datetime | None = None) -> dict[str, Any]:
    """Assemble the ayumi-scorecard-v1 artifact (pure; no I/O)."""
    cycle_row_ids = {r["ledger_row_id"] for r in ledger_rows or []
                     if isinstance(r, dict) and r.get("ledger_row_id")}
    conversions = _conversions_block(ledger_rows)
    card: dict[str, Any] = {
        "schema": SCORECARD_SCHEMA,
        "cycle_id": cycle_id,
        "run_id": run_id,
        "code_commit": code_commit,
        "generated_at_utc": _iso(now),
        "cells": _cells_block(cells_report, tft_rows),
        "corpse_coverage": _corpse_coverage_block(coverage_summary,
                                                  coverage_manifest_ref),
        "conversions": conversions,
        "findings_promoted": _findings_block(findings_records, cycle_row_ids),
        "compute_spent": _compute_block(evaluation_reads,
                                        hypotheses_processed,
                                        conversions.get("attempts")),
        "meta_test": MT.build_meta_test_block(meta_test_records,
                                              meta_test_cycle_number),
        "cohort_denominators": _cohort_block(tft_header, ledger_rows),
    }
    card["scorecard_id"] = scorecard_id(card)
    card["scorecard_ref"] = f"scorecard-{card['scorecard_id'][:12]}"
    missing = [b for b in BLOCKS if b not in card]
    if missing:  # defensive: the block tuple above is the schema contract
        raise ValueError(f"scorecard missing required blocks: {missing}")
    return card


def write_scorecard(card: dict[str, Any], path: Path) -> str:
    """Write atomically + sha256 sidecar; returns the artifact sha256."""
    if card.get("schema") != SCORECARD_SCHEMA:
        raise ValueError(
            f"refusing to write foreign schema {card.get('schema')!r} as "
            f"{SCORECARD_SCHEMA!r}")
    path = Path(path)
    sha = A.write_json_atomic(path, card)
    A.write_checksum_sidecar(path)
    return sha


def default_coverage_manifest_path() -> Path:
    """Default B0 coverage manifest anchored at the REPO ROOT (HIGH-1, Rin r1:
    the convert.py hook never passes an explicit path, so a scripts/-anchored
    default — parents[1] — resolved to a nonexistent <repo>/scripts/data/...
    file and left corpse_coverage permanently insufficient with a false
    diagnostics path)."""
    return REPO_ROOT / COVERAGE_MANIFEST_DEFAULT


def _manifest_ref(path: Path) -> str:
    """Artifact-body ref for the manifest: repo-relative when it lives under
    REPO_ROOT (keeps bodies + scorecard_id stable across checkouts/install
    locations for identical cycle data — LOW-1), absolute otherwise."""
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(REPO_ROOT))
    except ValueError:
        return str(resolved)


def load_coverage_summary(path: Path) -> dict[str, Any] | None:
    """Read the B0 manifest summary; None when the file is absent (loud on
    foreign schema / missing counts — fail-loud over silent assumption)."""
    path = Path(path)
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != COVERAGE_MANIFEST_SCHEMA:
        raise ValueError(
            f"coverage manifest at {path} carries foreign schema "
            f"{payload.get('schema')!r} != {COVERAGE_MANIFEST_SCHEMA!r} — refusing")
    summary = payload.get("summary")
    if (not isinstance(summary, dict) or "enumerated" not in summary
            or "exactly_replayable" not in summary):
        raise ValueError(
            f"coverage manifest {path} summary missing exactly_replayable/"
            "enumerated counts")
    return summary


def emit_for_cycle(*, cycle_id: str, run_id: str, code_commit: str,
                   out_dir: Path, ledger_path: Path,
                   findings_store_path: Path | None = None,
                   tft_dir: Path | None = None,
                   coverage_manifest_path: Path | None = None,
                   cells_report: dict[str, Any] | None = None,
                   run_summary: dict[str, Any] | None = None,
                   meta_test_records: list[dict[str, Any]] | None = None,
                   meta_test_cycle_number: int | None = None,
                   now: datetime | None = None) -> Path:
    """Read the cycle's inputs from disk, build + write the scorecard next to
    the run summary (``<out_dir>/runs/<run_id>/scorecard.json``).

    Absent inputs become insufficient blocks; corrupt/foreign inputs raise
    (the convert.py hook catches and warns without changing the cycle).
    """
    now = now or datetime.now(timezone.utc)
    ledger_path = Path(ledger_path)
    ledger_rows = (CL.read_rows(ledger_path)
                   if ledger_path.exists() else None)
    findings_records = None
    if findings_store_path is not None and Path(findings_store_path).exists():
        findings_records = ledger_v2.read_ledger(Path(findings_store_path))
    tft_header = None
    tft_rows = None
    if tft_dir is not None and (Path(tft_dir) / C.TFT_HEADER_NAME).exists():
        tft_header = C.open_tft(Path(tft_dir))
        # per-trade rows for the report-only ambiguity band (card 93b3ef3a);
        # a contract-invalid table raises here, which the convert.py hook
        # catches and warns on — the cycle itself never changes.
        tft_rows = list(C.iter_rows(Path(tft_dir)))
    cov_ref = (Path(coverage_manifest_path)
               if coverage_manifest_path else default_coverage_manifest_path())
    summary = run_summary or {}
    hypotheses = summary.get("hypotheses")
    card = build_scorecard(
        cycle_id=cycle_id, run_id=run_id, code_commit=code_commit,
        ledger_rows=ledger_rows,
        coverage_summary=load_coverage_summary(cov_ref),
        coverage_manifest_ref=_manifest_ref(cov_ref),
        findings_records=findings_records,
        cells_report=cells_report, tft_header=tft_header, tft_rows=tft_rows,
        evaluation_reads=summary.get("evaluation_reads"),
        hypotheses_processed=(len(hypotheses)
                              if isinstance(hypotheses, list) else None),
        meta_test_records=meta_test_records,
        meta_test_cycle_number=meta_test_cycle_number,
        now=now)
    out = Path(out_dir) / "runs" / run_id / "scorecard.json"
    write_scorecard(card, out)
    return out
