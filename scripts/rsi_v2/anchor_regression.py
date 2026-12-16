"""RSI2-10 v1 anchor regression under the v2 harness (card 604bc6e7 m3;
tiered baseline gate per card 13068b42, owner decision A+D 2026-11-27).

The 8 recorded baseline cells (kz-adx, dc-rsi, sq-vol, lbo x IS/OOS) must
reproduce the recorded aggregates (trade count, expectancy_r,
profit_factor, bars_used) under the v2 harness — the cycle-5 precedent
(card 0e9463ca) re-proven through the v2 per-trade emission path, so the
recorded aggregates and the new per-trade artifacts describe THE SAME
trades.

Recorded-source selection (card 13068b42 AC2): the re-recorded v2 anchor
manifest's ``baseline_cells`` (per-cell declarations + trade-set hashes)
govern once present; until then data/rsi/cycle-003-review.json stays the
recorded source. Comparison dispatch (AC1): recorded baselines carrying
tiered ``declarations`` (the OOS re-record) compare through the tiered
trade-hash path — hash-clean tier (ULP-tolerant floats, exact counts,
declared window) or declared-growth tier (bands + append-only prefix
proof); everything else — all IS cells and the legacy recorded source —
stays 0-tolerance bit-exact (no tolerances on IS).

Flow:
  1. plan the 8 cells through the B0 gate (recorded cycle-005 PASS is the
     accepted exact-replayability source for exactly this set — cited).
  2. pin RSI_* window envs from the RECORDED cycle-003 review (no hardcoded
     dates), import stageb (windows bind at import), init ONE market source
     (one DuckDB snapshot per run — copy-then-read only).
  3. run each cell through ``emission.run_cell_v2`` — the SAME pipeline the
     replay runner uses, with per-trade rows + features attached.
  4. 0-tolerance compare the v2 aggregates against the recorded baselines.
  5. write per-trade artifacts (trades.json + sidecar + COMPLETE markers)
     and the comparison report to --out.

Exit 0 iff all 8 cells match. A mismatch names the exact deltas and does
NOT tune anything (manifest section 9: report deltas, never force a match).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
# CLI bootstrap: run as a file, this module still needs scripts/ on sys.path
# (rsi_v2 package + the v1 stageb runner it imports).
_scripts = str(Path(__file__).resolve().parents[1])
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

from rsi_v2 import (
    b0_gate,  # noqa: E402
    emission,  # noqa: E402
)
from rsi_v2.artifacts import write_checksum_sidecar, write_json_atomic  # noqa: E402

RECORDED_REVIEW = "data/rsi/cycle-003-review.json"
COMPARATOR_SCHEMA = "ayumi-rsi-v2-anchor-regression-v1"
#: the v2 anchor manifest (baseline_cells recorded source, card 13068b42).
#: When this manifest carries the re-recorded ``baseline_cells`` (schema
#: ayumi-v2-anchor-set-manifest-v2) the gate compares against THEM; the
#: cycle-003 review remains the fallback recorded source (0-tolerance).
RECORDED_MANIFEST = "data/rsi/v2-anchor-set.json"
MANIFEST_SCHEMA_V2 = "ayumi-v2-anchor-set-manifest-v2"

# ---------------------------------------------------------------------------
# B6-2 v1 baseline regression gate (card 49caeb37, RSI2-10 segment B6)
# ---------------------------------------------------------------------------
#: per-cycle gate report schema (pure evaluation; wiring lives in the
#: cycle runner, which appends the per-cell verdict rows to the ledger).
GATE_SCHEMA = "ayumi-rsi-v2-baseline-gate-verdict-v2"
#: the four compared aggregate metrics (checklist edge case 3).
GATE_METRICS = ("n_trades", "expectancy_r", "profit_factor", "bars_used")
#: float metrics eligible for declared ULP / growth-band tolerance (the
#: OOS tiered compare only — n_trades and bars_used are ints, and IS
#: cells stay 0-tolerance bit-exact; card 13068b42 AC1).
FLOAT_METRICS = ("expectancy_r", "profit_factor")
#: recorded container lineage for the cycle-003 anchor pins; a recorded
#: successor digest is equally acceptable (any other lineage = red).
RECORDED_LINEAGE = "ayumi-rsi-runner:rin-verified"
#: the host-side replay basis (replay.container_digest fallback): the pins
#: apply to the RECORDED v1 numbers, so a host run is acceptable only when
#: its basis explicitly carries that recorded lineage.
HOST_RUN_DIGEST = "host-run:no-container"
DEFECT_CARD_INSTRUCTION = (
    "BASELINE GATE RED: file a defect card naming the red cell(s) and the "
    "exact metric deltas; NEVER re-pin or tune anchors inside a build or a "
    "cycle (OOS anchor decision is HOLD, Ava); STOP and surface to Ava.")


def canonical_metric(value: Any) -> str:
    """Canonical serialization for one 0-tolerance metric: equality of the
    canonical strings is the exact-equality contract (no float-repr drift:
    the same float always serializes identically; an int never equals a
    float with a fractional part). Deterministic, env-free."""
    if isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return json.dumps(value, sort_keys=True)


def compare_cell(cell_id: str, recorded: dict[str, Any],
                 replayed: dict[str, Any]) -> dict[str, Any]:
    """One anchor cell's verdict. Dispatch: a recorded baseline carrying
    tiered ``declarations`` (the v2 re-recorded manifest, card 13068b42
    AC1) compares through the tiered trade-hash path; everything else
    keeps the 0-tolerance exact-equality contract (IS cells and the
    legacy v1 recorded source stay bit-exact — no tolerances)."""
    declarations = recorded.get("declarations")
    if isinstance(declarations, dict) and declarations.get("tiered") is True:
        return compare_cell_tiered(cell_id, recorded, replayed, declarations)
    rec = {k: recorded.get(k) for k in GATE_METRICS}
    got = {k: replayed.get(k) for k in GATE_METRICS}
    exact = {k: canonical_metric(rec[k]) == canonical_metric(got[k])
             for k in GATE_METRICS}
    ok = all(exact.values())
    return {
        "cell_id": cell_id,
        "recorded": rec,
        "replayed": got,
        "match": exact,
        "match_all": ok,
        "verdict": "green" if ok else "red",
        "deltas": ({k: {"recorded": rec[k], "replayed": got[k]}
                    for k in GATE_METRICS if not exact[k]}),
    }


def floats_within(got: Any, recorded: Any, max_ulps: int) -> bool:
    """ULP-tolerant float equality (card 13068b42 AC1b): two finite
    floats match when bit-identical or within ``max_ulps`` units-in-the-
    last-place of the coarser operand. Non-floats (ints, None) fall back
    to the exact canonical contract; non-finite floats only match
    bit-identically."""
    if not isinstance(got, float) or not isinstance(recorded, float):
        return canonical_metric(got) == canonical_metric(recorded)
    if not (math.isfinite(got) and math.isfinite(recorded)):
        return repr(got) == repr(recorded)
    if got == recorded:
        return True
    span = max(math.ulp(got), math.ulp(recorded))
    return abs(got - recorded) <= max_ulps * span


def prefix_trades_sha256(rows: list[dict[str, Any]], k: int) -> str:
    """Canonical sha256 over the FIRST ``k`` emitted per-trade rows, the
    same serialization write_json_atomic uses (indent=2, sort_keys,
    trailing newline). The append-only proof of the tiered compare: at
    re-record time the recorded prefix hash pins the first ``n_trades``
    rows; a later replay matches it iff every pre-existing trade row is
    bit-unchanged (any modified or dropped historical trade breaks the
    prefix even when the trade COUNT sits inside the declared band)."""
    body = json.dumps(list(rows[:max(k, 0)]), indent=2,
                      sort_keys=True) + "\n"
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def normalize_declarations(cell_id: str,
                           declarations: dict[str, Any]) -> dict[str, Any]:
    """Validate one cell's tiered declarations (fail-closed — a malformed
    declaration must never silently widen a band). Raises ValueError."""
    if declarations.get("tiered") is not True:
        raise ValueError(
            f"cell {cell_id!r}: tiered declarations must carry "
            "tiered=true")
    window = declarations.get("window")
    growth = declarations.get("growth")
    tol = declarations.get("metric_tolerance")
    bands = declarations.get("growth_metric_bands")
    if not all(isinstance(x, dict) for x in (window, growth, tol, bands)):
        raise ValueError(
            f"cell {cell_id!r}: declarations require window/growth/"
            "metric_tolerance/growth_metric_bands objects")
    max_growth_bars = window.get("max_window_growth_bars")
    max_new_trades = growth.get("max_new_trades")
    max_ulps = tol.get("max_ulps")
    band_expr = bands.get("expectancy_r_abs")
    band_pf = bands.get("profit_factor_abs")
    for name, val in (("window.max_window_growth_bars", max_growth_bars),
                      ("growth.max_new_trades", max_new_trades),
                      ("metric_tolerance.max_ulps", max_ulps)):
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ValueError(
                f"cell {cell_id!r}: declarations.{name} must be a "
                f"non-negative int, got {val!r}")
    for name, val in (("expectancy_r_abs", band_expr),
                      ("profit_factor_abs", band_pf)):
        if (not isinstance(val, (int, float)) or isinstance(val, bool)
                or not math.isfinite(val) or val <= 0):
            raise ValueError(
                f"cell {cell_id!r}: declarations.growth_metric_bands."
                f"{name} must be a positive finite number, got {val!r}")
    return {
        "max_window_growth_bars": max_growth_bars,
        "max_new_trades": max_new_trades,
        "max_ulps": max_ulps,
        "growth_metric_bands": {"expectancy_r_abs": float(band_expr),
                                "profit_factor_abs": float(band_pf)},
    }


def compare_cell_tiered(cell_id: str, recorded: dict[str, Any],
                        replayed: dict[str, Any],
                        declarations: dict[str, Any]) -> dict[str, Any]:
    """One OOS anchor cell's tiered verdict (card 13068b42 AC1, owner
    decision A+D 2026-11-27). Tiers:

    * ``hash-clean`` — the replayed trade-set artifact hash equals the
      recorded one: the whole trades payload (rows + bars meta) is
      bit-unchanged, so floats compare ULP-tolerant and counts exact.
      Any drift beyond the declared ULP band is real signal → RED.
    * ``declared-growth`` — the hash differs (corpus freeze grew the
      window): GREEN only when EVERY declared band holds —
        (a) trade growth within ``max_new_trades`` (no shrink),
        (b) recorded prefix hash reproduced (append-only: no existing
            trade row modified or dropped),
        (c) metric drift within the declared growth bands,
        (d) bars_used within the declared window growth
            (shortfall REDs too — a shrinking window is unexplained).
      Any band breach — an unexplained new trade, a rewritten trade
      history, window growth beyond declaration — REDs, keeping the
      gate's hard RED power for genuine signal.
    """
    decl = normalize_declarations(cell_id, declarations)
    rec = {k: recorded.get(k) for k in GATE_METRICS}
    got = {k: replayed.get(k) for k in GATE_METRICS}
    rec_sha = recorded.get("trades_sha256")
    got_sha = replayed.get("trades_sha256")
    rec_prefix = recorded.get("prefix_trades_sha256")
    got_prefix = replayed.get("prefix_trades_sha256")
    hash_clean = bool(rec_sha) and rec_sha == got_sha
    tier = "hash-clean" if hash_clean else "declared-growth"
    checks: dict[str, bool] = {}
    # (a) trade count: exact when hash-clean; inside the declared growth
    # band otherwise (negative delta = dropped trades = unexplained).
    if hash_clean:
        checks["n_trades"] = (canonical_metric(rec["n_trades"])
                              == canonical_metric(got["n_trades"]))
    else:
        delta = (got["n_trades"] - rec["n_trades"]
                 if isinstance(got["n_trades"], int)
                 and isinstance(rec["n_trades"], int) else None)
        checks["trade_growth_band"] = (delta is not None
                                       and 0 <= delta <= decl["max_new_trades"])
    # (b) append-only proof: whenever the full hashes differ, the first
    # recorded-n_trades rows must reproduce the recorded prefix hash.
    checks["trade_set_prefix"] = (
        True if hash_clean
        else bool(rec_prefix) and rec_prefix == got_prefix)
    # (c) float metrics: ULP tolerance on an unchanged trade set; the
    # declared growth bands over a declared-grown trade set.
    metric_checks: dict[str, bool] = {}
    for m in FLOAT_METRICS:
        if hash_clean:
            metric_checks[m] = floats_within(got[m], rec[m], decl["max_ulps"])
        else:
            band = decl["growth_metric_bands"][f"{m}_abs"]
            metric_checks[m] = (isinstance(got[m], float)
                                and isinstance(rec[m], float)
                                and abs(got[m] - rec[m]) <= band)
    checks.update(metric_checks)
    # n_trades is never tolerance-compared in the tiered path (it IS the
    # growth axis); hash-clean equality was checked above.
    # (d) bars_used vs the declared window: declared_bars <= replayed
    # <= declared_bars + max_window_growth_bars (RED beyond declaration
    # in either direction — shrink is unexplained, growth beyond band
    # is unexplained).
    declared_bars = rec["bars_used"]
    checks["bars_within_declared_window"] = (
        isinstance(got["bars_used"], int)
        and isinstance(declared_bars, int)
        and declared_bars <= got["bars_used"]
        <= declared_bars + decl["max_window_growth_bars"])
    match = {
        "n_trades": checks["n_trades"] if hash_clean
        else checks["trade_growth_band"],
        "expectancy_r": metric_checks["expectancy_r"],
        "profit_factor": metric_checks["profit_factor"],
        "bars_used": checks["bars_within_declared_window"],
    }
    ok = all(checks.values())
    deltas: dict[str, Any] = {}
    for name, passed in checks.items():
        if passed:
            continue
        if name in GATE_METRICS:
            deltas[name] = {"recorded": rec[name], "replayed": got[name]}
        elif name == "trade_growth_band":
            deltas[name] = {"recorded": rec["n_trades"],
                            "replayed": got["n_trades"],
                            "band": decl["max_new_trades"]}
        elif name == "bars_within_declared_window":
            deltas[name] = {"recorded": declared_bars,
                            "replayed": got["bars_used"],
                            "max_window_growth_bars":
                            decl["max_window_growth_bars"]}
        else:
            deltas[name] = {"recorded": rec_prefix,
                            "replayed": got_prefix,
                            "note": "recorded trade history changed — "
                                    "append-only prefix proof failed"}
    return {
        "cell_id": cell_id,
        "tier": tier,
        "recorded": rec,
        "replayed": got,
        "trade_set": {"recorded_sha256": rec_sha,
                      "replayed_sha256": got_sha,
                      "recorded_prefix_sha256": rec_prefix,
                      "replayed_prefix_sha256": got_prefix},
        "checks": checks,
        "match": match,
        "match_all": ok,
        "verdict": "green" if ok else "red",
        "deltas": deltas,
    }


def evaluate_baseline_gate(cells: dict[str, tuple[dict[str, Any], dict[str, Any]]],
                           *, lineage_digest: str | None,
                           lineage_basis: str | None = None,
                           feed_quality: dict[str, Any] | None = None,
                           recorded_source: str = RECORDED_REVIEW,
                           ) -> dict[str, Any]:
    """Pure gate evaluation over {cell_id: (recorded, replayed)} — 0
    tolerance per cell, lineage check (recorded lineage or recorded
    successor only), degraded-feed provenance FLAGGED (never silently
    compared). Deterministic: sorted cells, env-free bodies, no wall clock
    (the ledger row layer owns the clock headers)."""
    verdicts = [compare_cell(cid, rec, rep)
                for cid, (rec, rep) in sorted(cells.items())]
    if lineage_digest == RECORDED_LINEAGE:
        lineage_ok, lineage_note = True, "recorded lineage match"
    elif lineage_digest == HOST_RUN_DIGEST:
        carries = bool(lineage_basis) and "rin-verify" in lineage_basis
        lineage_ok = carries
        lineage_note = ("host-side replay; basis carries the recorded "
                        "lineage" if carries else
                        "host-side replay whose basis does NOT carry the "
                        "recorded lineage — lineage mismatch")
    else:
        lineage_ok = False
        lineage_note = (f"lineage {lineage_digest!r} is neither the recorded "
                        f"lineage nor a recorded successor — mismatch")
    fq_status = (feed_quality or {}).get("status")
    degraded = fq_status in ("degraded", "unverified")
    tiered = [v for v in verdicts if v.get("tier")]
    if tiered and len(tiered) == len(verdicts):
        tolerance_note = ("tiered (card 13068b42 AC1): OOS cells compare "
                          "trade-set hash tiers + declared growth bands "
                          "+ ULP-tolerant floats + declared window; IS "
                          "cells stay 0-tolerance bit-exact")
    elif tiered:
        tolerance_note = ("mixed: " + str(len(tiered)) + " tiered OOS "
                          "cell(s), " + str(len(verdicts) - len(tiered))
                          + " 0-tolerance cell(s)")
    else:
        tolerance_note = ("0 (exact equality after canonical serialization "
                          "on " + ", ".join(GATE_METRICS) + ")")
    all_green = all(v["match_all"] for v in verdicts) and lineage_ok
    report: dict[str, Any] = {
        "schema": GATE_SCHEMA,
        "recorded_source": recorded_source,
        "tolerance": tolerance_note,
        "container_lineage": {"digest": lineage_digest,
                              "basis": lineage_basis,
                              "recorded_expected": RECORDED_LINEAGE,
                              "ok": lineage_ok,
                              "note": lineage_note},
        "feed_quality_flag": {"status": fq_status, "flagged": degraded,
                              "source": "prior cycle feed_quality provenance",
                              "note": ("degraded-feed provenance on the "
                                       "anchor comparison inputs — surfaced, "
                                       "never silently compared"
                                       if degraded else
                                       "feed-quality provenance ok/absent")},
        "cells": verdicts,
        "verdict": "GREEN" if all_green else "RED",
    }
    if not all_green:
        report["defect_card_instruction"] = DEFECT_CARD_INSTRUCTION
    if degraded:
        report["degraded_feed_note"] = (
            "degraded/unverified feed provenance flagged on this gate run; "
            "a red verdict here must name it, and a green verdict must not "
            "be read as clean-feed")
    return report


def load_recorded_from_manifest(manifest_path: Path) -> dict[str, Any] | None:
    """Recorded baselines from the v2 anchor manifest's ``baseline_cells``
    (card 13068b42 AC2 — the re-recorded source carrying per-cell
    declarations + trade-set hashes). Returns None when the manifest is
    absent or still the v1 schema (caller falls back to the recorded
    cycle-003 review, 0-tolerance)."""
    manifest_path = Path(manifest_path)
    if not manifest_path.exists():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if (payload.get("schema") != MANIFEST_SCHEMA_V2
            or not isinstance(payload.get("baseline_cells"), dict)):
        return None
    baselines: dict[str, dict[str, Any]] = {}
    anchors: dict[str, tuple[str, str, int]] = {}
    for cell_id, cell in payload["baseline_cells"].items():
        if not isinstance(cell, dict):
            return None
        recorded = cell.get("recorded")
        window = cell.get("window") or {}
        if not isinstance(recorded, dict):
            return None
        baselines[cell_id] = {
            "n_trades": recorded.get("n_trades"),
            "expectancy_r": recorded.get("expectancy_r"),
            "profit_factor": recorded.get("profit_factor"),
            "bars_used": recorded.get("bars_used"),
            "trades_sha256": cell.get("trades_sha256"),
            "prefix_trades_sha256": cell.get("prefix_trades_sha256"),
            "declarations": cell.get("declarations"),
        }
        wkey = cell_id.rsplit("@", 1)[-1]
        if (wkey not in anchors and window.get("start")
                and window.get("end")):
            anchors[wkey] = (window["start"], window["end"],
                             int(window.get("bar_cap", 0) or 0))
    return {"baselines": baselines, "anchors": anchors,
            "manifest_sha256": payload.get("manifest_sha256"),
            "created_at_utc": payload.get("created_at_utc")}


def run_per_cycle(out_dir: Path, live_db: str | None = None,
                  market_factory: Any = None) -> dict[str, Any]:
    """Production per-cycle gate entry point: replay the 8 recorded anchor
    cells through the deterministic B1 machinery and return the gate
    report (also written under ``out_dir/anchor_regression.json`` as the
    cycle's gate artifact). Raises on replay failure — a crashed gate is
    NEVER green (the runner converts any exception into a loud red)."""
    report = run(Path(out_dir), live_db=live_db, market_factory=market_factory)
    manifest = json.loads((Path(out_dir) / "run_manifest.json").read_text(
        encoding="utf-8"))
    cells = {cid: (v["recorded"], v["replayed"])
             for cid, v in report["cells"].items()}
    gate = evaluate_baseline_gate(
        cells,
        lineage_digest=manifest.get("container_digest"),
        lineage_basis=manifest.get("container_digest_basis"),
        recorded_source=report.get("recorded_source"))
    gate["replay_report"] = {"verdict": report["verdict"],
                             "artifact": str(Path(out_dir) / "anchor_regression.json")}
    write_json_atomic(Path(out_dir) / "baseline-gate-report.json",
                      {k: v for k, v in gate.items() if k != "replay_report"})
    write_checksum_sidecar(Path(out_dir) / "baseline-gate-report.json")
    return gate


def read_json_recorded(path: Path, *, attempts: int = 3,
                       backoff_s: float = 0.25) -> dict[str, Any]:
    """Defensively parse a recorded-input JSON file (card 36dfebd0).

    Recorded inputs (cycle-003-review.json et al.) are rewritten by
    re-review tooling with a PLAIN non-atomic ``write_text``
    (scripts/rsi_cycle_runner_stageb.py writes the 136 KB review in
    place) — a concurrent gate read can observe a truncated file and
    die on JSONDecodeError. Retry with a short bounded backoff on a
    transient decode failure; on final failure raise LOUDLY naming the
    path and the parse error. This never tolerates bad data — it only
    rides out a torn write window."""
    import time

    path = Path(path)
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            last = exc
            if attempt < attempts:
                time.sleep(backoff_s)
    raise RuntimeError(
        f"recorded input {path} is not valid JSON after {attempts} reads "
        f"(non-atomic concurrent rewrite?): {type(last).__name__}: {last}"
    ) from last


def load_recorded(
    review_path: Path, **read_kwargs: Any,
) -> tuple[dict[str, dict], dict[str, tuple[str, str, int]]]:
    """(per-cell recorded baselines, window anchors) from the recorded review."""
    payload = read_json_recorded(review_path, **read_kwargs)
    cells = payload["cells"]
    anchors: dict[str, tuple[str, str, int]] = {}
    baselines: dict[str, dict] = {}
    for key, cell in cells.items():
        if key.count("@") != 1:
            continue
        window = key.rsplit("@", 1)[1]
        bars = cell.get("bars", {})
        trades = cell.get("trades", {})
        if window not in anchors and bars.get("window_start") and bars.get("window_end"):
            anchors[window] = (bars["window_start"], bars["window_end"],
                               int(bars.get("bar_cap", 0) or 0))
        baselines[key] = {
            "n_trades": trades.get("count"),
            "expectancy_r": trades.get("expectancy_r"),
            "profit_factor": trades.get("profit_factor"),
            "bars_used": bars.get("bars_used"),
        }
    return baselines, anchors


def compare(baseline: dict[str, Any], v2_cell: dict[str, Any]) -> dict[str, Any]:
    """0-tolerance comparison, exact equality on all four metrics (the
    legacy helper — still the pinned unit-test surface; the per-cycle
    gate compares through ``compare_cell``)."""
    t = v2_cell["trades"]
    got = {"n_trades": t.get("count"), "expectancy_r": t.get("expectancy_r"),
           "profit_factor": t.get("profit_factor"),
           "bars_used": v2_cell["bars"].get("bars_used")}
    exact = {k: (baseline.get(k) == got.get(k)) for k in got}
    exact["all"] = all(exact.values())
    deltas = {k: {"recorded": baseline.get(k), "v2": got.get(k)}
              for k, ok in exact.items() if k != "all" and not ok}
    return {"recorded": baseline, "v2": got, "match": exact, "deltas": deltas}


class AnchorWindowGuardError(RuntimeError):
    """Card 5f62d261 design (b): the imported stageb module's WINDOWS do
    not equal the manifest's anchor windows (IS and OOS, both bounds).
    Fail-closed BEFORE any bar is replayed — never fall back to module
    defaults."""


def assert_stageb_windows_match_anchors(stageb: Any,
                                        anchors: dict[str, tuple[str, str, int]]
                                        ) -> None:
    """Card 5f62d261 design (b) — the fail-closed window guard.

    WINDOWS binds at stageb import; the env pin in
    ``pin_windows_from_anchors`` is a silent no-op when the module was
    already imported (e.g. by any pre-gate code path), which is exactly
    how the 2026-12-16T1241Z run replayed the four OOS anchor cells over
    the ACTIVE HOLDOUT. This guard refuses, with a named error listing
    both windows' both bounds, unless the imported module's effective
    WINDOWS equal the manifest anchor windows. Call it BEFORE any bar is
    replayed."""
    expected: dict[str, tuple[str, str]] = {}
    for window in ("IS", "OOS"):
        if window not in anchors:
            raise AnchorWindowGuardError(
                f"no recorded anchor for window {window} — refusing to "
                "replay (card 5f62d261 window guard)")
        expected[window] = (str(anchors[window][0]), str(anchors[window][1]))
    actual: dict[str, tuple[str, str]] = {}
    for window in ("IS", "OOS"):
        bounds = stageb.WINDOWS.get(window)
        if not (isinstance(bounds, tuple) and len(bounds) == 2):
            raise AnchorWindowGuardError(
                f"stageb WINDOWS has no well-formed bounds for {window}: "
                f"{bounds!r} — refusing to replay (card 5f62d261 window "
                "guard)")
        actual[window] = (str(bounds[0]), str(bounds[1]))
    if actual != expected:
        raise AnchorWindowGuardError(
            "stageb WINDOWS do not match the manifest anchor windows — "
            "refusing to replay a single bar (card 5f62d261 design (b); "
            "WINDOWS binds at import, so the env pin after any earlier "
            "import is a no-op): "
            f"IS expected={expected['IS']} actual={actual['IS']}; "
            f"OOS expected={expected['OOS']} actual={actual['OOS']}")


def run(out_dir: Path, live_db: str | None = None, market_factory: Any = None,
        anchor_manifest_path: Path | None = None) -> dict:
    from rsi_v2.b0_gate import ANCHOR_CELL_IDS

    review_path = REPO_ROOT / RECORDED_REVIEW
    manifest_path = (Path(anchor_manifest_path)
                     if anchor_manifest_path is not None
                     else REPO_ROOT / RECORDED_MANIFEST)
    # Recorded-source selection (card 13068b42): the re-recorded v2
    # manifest's baseline_cells (tiered declarations + trade-set hashes)
    # govern once it exists; until then the cycle-003 review stays the
    # recorded source (0-tolerance, unchanged behavior).
    recorded_v2 = load_recorded_from_manifest(manifest_path)
    if recorded_v2 is not None:
        baselines = recorded_v2["baselines"]
        anchors = recorded_v2["anchors"]
        recorded_source = (str(manifest_path.relative_to(REPO_ROOT))
                           + " baseline_cells (v2 re-record "
                           + str(recorded_v2.get("created_at_utc")) + ")")
    else:
        baselines, anchors = load_recorded(review_path)
        recorded_source = RECORDED_REVIEW

    # 1. B0 gate: the 8 anchors replay on the recorded cycle-005 precedent.
    plan = b0_gate.plan_cells(list(ANCHOR_CELL_IDS), b0_manifest_path=None,
                              repo_root=REPO_ROOT)
    if sorted(plan["planned"]) != sorted(ANCHOR_CELL_IDS):
        raise RuntimeError(
            f"B0 gate refused the anchor plan: {plan['refused']} — refusing to run")

    # 2. pin + import + one market source
    emission.pin_windows_from_anchors(anchors)
    stageb = emission.get_stageb()
    # Fail-closed window guard (card 5f62d261 design (b)): refuse BEFORE
    # any bar is replayed unless the imported module's WINDOWS equal the
    # manifest anchor windows. No fallback to module defaults.
    assert_stageb_windows_match_anchors(stageb, anchors)
    market = (market_factory() if market_factory is not None
              else stageb.MarketBars(live_db=live_db or None))
    stageb.init_market_source(market)

    out_dir.mkdir(parents=True, exist_ok=True)

    # 3.+4. run each anchor cell through the v2 harness and compare
    results: dict[str, Any] = {}
    replayed_hashes: dict[str, dict[str, str]] = {}
    all_ok = True
    for cid in sorted(ANCHOR_CELL_IDS):
        fam, window = cid.split("@")
        result = emission.run_cell_v2(stageb, fam, "", {}, "M15", window,
                                      anchors.get(window, ("", "", 60000))[2] or 60000)
        cell_payload, rows = result["cell"], result["rows"]
        record = emission.write_cell_artifacts(out_dir, cell_payload, rows)
        trades = cell_payload["trades"]
        replayed = {
            "n_trades": trades.get("count"),
            "expectancy_r": trades.get("expectancy_r"),
            "profit_factor": trades.get("profit_factor"),
            "bars_used": cell_payload["bars"].get("bars_used"),
            "trades_sha256": record["trades_sha256"],
            # Append-only prefix proof over the recorded trade count
            # (card 13068b42): pins the first n_trades rows at compare
            # time so the tiered gate can distinguish growth from
            # rewritten history.
            "prefix_trades_sha256": (
                prefix_trades_sha256(rows, baselines[cid].get("n_trades"))
                if isinstance(baselines[cid].get("n_trades"), int)
                and baselines[cid].get("n_trades") >= 0 else None),
        }
        # Tier-aware verdict (card 13068b42 AC1): tiered declarations on
        # the recorded side dispatch to the trade-hash tier compare;
        # everything else stays the 0-tolerance exact contract.
        verdict = compare_cell(cid, baselines[cid], replayed)
        # hash provenance lives at verdict top level on BOTH dispatch
        # paths (legacy IS verdicts carry no hashes inside "replayed"):
        # the re-record harness + run manifest read them from here.
        verdict["trades_sha256"] = replayed["trades_sha256"]
        verdict["prefix_trades_sha256"] = replayed["prefix_trades_sha256"]
        verdict["row_count"] = record["row_count"]
        # window provenance for the re-record harness (baseline_cells)
        verdict["window_start"] = cell_payload["bars"].get("window_start")
        verdict["window_end"] = cell_payload["bars"].get("window_end")
        results[cid] = verdict
        # the replayed hash map is kept separately: legacy (IS) verdicts
        # carry no hashes in "replayed" — the run manifest still needs
        # them for every cell (failure first seen live 2026-11-27: a
        # KeyError here killed the run AFTER the report was written).
        replayed_hashes[cid] = {"trades_sha256": replayed["trades_sha256"],
                                "prefix_trades_sha256":
                                replayed["prefix_trades_sha256"]}
        all_ok = all_ok and verdict["match_all"]
        print(f"[anchor] {cid}: n {verdict['recorded']['n_trades']}->"
              f"{verdict['replayed']['n_trades']} expR {verdict['recorded']['expectancy_r']}->"
              f"{verdict['replayed']['expectancy_r']} "
              f"tier={verdict.get('tier', 'exact')} "
              f"match={verdict['match_all']}", flush=True)

    report = {
        "schema": COMPARATOR_SCHEMA,
        "card": "604bc6e7-af8d-45f5-9ce2-768c15c064aa",
        "recorded_source": recorded_source,
        "recorded_generated_at": read_json_recorded(review_path).get("generated_at"),
        "precedent": ("data/rsi/cycle-005-baseline-regression.json (PASS, "
                      "0-tolerance) — the B0-gate input for exactly this set"),
        "b0_gate": plan["gate_sources"],
        "tolerance": "0 (exact equality on trade count, expectancy_r, "
                     "profit_factor, bars_used)",
        "cells": results,
        "verdict": "PASS" if all_ok else "FAIL",
    }
    write_json_atomic(out_dir / "anchor_regression.json", report)
    write_checksum_sidecar(out_dir / "anchor_regression.json")

    # RSI2-15: an anchor run is a replay run — write the full run manifest
    # (per-cell checksums + source-bar hashes + env fingerprint + anchors).
    from rsi_v2 import artifacts as A
    from rsi_v2 import replay as _replay
    hashes = _replay.source_bar_hashes(market, ("M15", "H1"))
    manifest = A.build_run_manifest(
        run_id=f"anchor-{out_dir.name}",
        code_commit=_replay.code_commit(),
        container_digest=_replay.container_digest()[0],
        container_digest_basis=_replay.container_digest()[1],
        env_fingerprint=_replay.env_fingerprint(),
        source_bar_hashes=hashes,
        seeds={"note": "no RNG in the v1/v2 replay path", "values": {}},
        anchors={"windows": {w: tuple(v) for w, v in stageb.WINDOWS.items()},
                 "rr_floor": stageb._rr_floor_anchor(),
                 "recorded_review": RECORDED_REVIEW},
        schema_versions={"trades": A.TRADES_SCHEMA, "run_manifest": A.RUN_MANIFEST_SCHEMA,
                         "comparator": COMPARATOR_SCHEMA},
        b0_gate=plan,
        cells={cid: {"status": "run",
                     "trades_sha256": replayed_hashes[cid]["trades_sha256"],
                     "row_count": r["row_count"],
                     "anchor_match": r["match_all"]}
               for cid, r in results.items()},
    )
    manifest["verdict"] = report["verdict"]
    write_json_atomic(out_dir / "run_manifest.json", manifest)
    write_checksum_sidecar(out_dir / "run_manifest.json")
    market.close()
    print(f"[anchor] verdict={report['verdict']} -> {out_dir / 'anchor_regression.json'}",
          flush=True)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="artifact output dir")
    parser.add_argument("--live-db", default=None, help="live DuckDB path override")
    args = parser.parse_args(argv)
    report = run(Path(args.out), live_db=args.live_db)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
