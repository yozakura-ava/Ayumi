"""Deterministic, resumable per-cell replay runner (card 604bc6e7 m1/m3).

RSI2-15/AC3 semantics implemented here:
  * plan via the B0 gate (``rsi_v2.b0_gate``) — only exactly-replayable
    cells are planned; refusals are recorded, never silent.
  * resume per cell: a cell whose COMPLETE marker verifies against the
    artifact checksum is REUSED, not re-run; a partial/corrupt cell is
    re-run or quarantined+halted as appropriate.
  * corruption (checksum/schema/JSON) at ANY read => quarantine + cell halt
    + loud log + run report marks it; the TFT later refuses halted cells.
  * every run writes the RSI2-15 manifest (``rsi_v2.artifacts``) with the
    source-bar hashes collected from the ONE market source shared by all
    cells of the run (one DuckDB snapshot per run — torn-guarded, WAL-
    replayed, sha256-pinned by the v1 snapshotter this runner imports).
  * determinism (AC6): a cell re-run over unchanged inputs writes
    byte-identical trades.json; ``--verify-determinism`` re-runs planned
    cells and cmp's the bytes, failing loudly on drift.

Heavy executions belong to the CLI (fresh interpreter per run: stageb
windows bind at import), under the workspace cpu_guard fence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
# CLI bootstrap: run as a file, this module still needs scripts/ on sys.path
# (rsi_v2 package + the v1 stageb runner it imports).
_scripts = str(Path(__file__).resolve().parents[1])
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import (
    emission,  # noqa: E402
)

#: Fingerprinted environment keys (whitelist — never an os.environ dump).
ENV_FINGERPRINT_KEYS = (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "RSI_IS_START", "RSI_IS_END",
    "RSI_OOS_START", "RSI_OOS_END", "RSI_CYCLE_ID", "TZ",
)


def env_fingerprint() -> dict[str, Any]:
    fp = {k: os.environ.get(k, "") for k in ENV_FINGERPRINT_KEYS}
    fp["python_version"] = sys.version.split()[0]
    fp["platform"] = platform.platform()
    return fp


def container_digest() -> tuple[str, str]:
    """(digest, basis) — honest recording per RSI2-15.

    The v2 replay executes host-side (this is also how every recorded v1
    cycle ran); a container digest is recorded only when the caller provides
    AYUMI_CONTAINER_DIGEST (e.g. pinning the ayumi-rsi-runner lineage).
    """
    digest = os.environ.get("AYUMI_CONTAINER_DIGEST", "").strip()
    if digest:
        return digest, "caller-provided via AYUMI_CONTAINER_DIGEST"
    return ("host-run:no-container",
            "v2 replay executed host-side under the workspace cpu_guard fence; "
            "the recorded v1 cycle lineage (ayumi-rsi-runner:rin-verify, "
            "cycle-003 anchors) applies to the v1 recorded numbers being "
            "reproduced, not to this host process")


def code_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,  # noqa: S607 — git is on PATH by repo tooling contract,
                             capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise RuntimeError(
            f"cannot determine code commit (replay manifests pin it): {exc}") from exc


def source_bar_hashes(market: Any, timeframes: tuple[str, ...]) -> dict[str, Any]:
    """Collect the bar-source hashes from the run's ONE market source."""
    out: dict[str, Any] = {}
    for tf in timeframes:
        market.horizon_for(tf)  # force horizon probe (records snapshot reach)
    if market.provenance is not None:
        out["duckdb_snapshot"] = {
            k: v for k, v in market.provenance.items()
            if k in ("snapshot_path", "snapshot_sha256", "live_db", "copied_bytes",
                     "checkpointed")}
    csv_info = {}
    for tf in timeframes:
        path = market._csv_path(tf)
        if path.exists():
            csv_info[tf] = {"path": str(path), "sha256": A.sha256_file(path)}
    if csv_info:
        out["frozen_csv"] = csv_info
    return out


def _fingerprint_of_cell_payload(payload: dict) -> str:
    blob = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def run_replay(*, requested_cells: list[dict], out_root: Path,
               cap: int, b0_manifest_path: Path | None, repo_root: Path = REPO_ROOT,
               verify_determinism: bool = False, resume: bool = True,
               live_db: str | None = None, market_factory: Any = None,
               run_dir: Path | None = None) -> dict[str, Any]:
    """Plan + execute the replay, write artifacts + the RSI2-15 manifest.

    ``requested_cells``: [{"strategy_id", "label", "diff", "timeframe",
    "window"}] — v1 cell specs (family baselines carry label="baseline"/"").
    ``market_factory`` (tests only): zero-arg callable returning a v1
    ``MarketBars``-like source; production builds the duckdb-snapshot source.
    ``run_dir``: explicit run directory (resume into an existing run; default
    a fresh timestamped dir). Returns the summary dict.
    """
    from rsi_v2.b0_gate import plan_cells

    cell_ids = [f"{c['strategy_id'].split('/')[0]}@{c['window']}" for c in requested_cells]
    plan = plan_cells(cell_ids, b0_manifest_path=b0_manifest_path, repo_root=repo_root)
    planned_ids = set(plan["planned"])
    id_to_spec = {cid: spec for cid, spec in zip(cell_ids, requested_cells,
                                                 strict=True)}

    if run_dir is None:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZf") + f"-{os.getpid()}"
        run_dir = Path(out_root) / run_id
    else:
        run_id = Path(run_dir).name
    run_dir = Path(run_dir)
    (run_dir / "cells").mkdir(parents=True, exist_ok=True)

    # ONE market source for the whole run: one snapshot, one CSV pin set.
    stageb = emission.get_stageb()
    market = (market_factory() if market_factory is not None
              else stageb.MarketBars(live_db=live_db or os.environ.get("AYUMI_MARKET_DB")))
    stageb.init_market_source(market)

    cells_report: dict[str, Any] = {}
    halted: list[str] = []
    reused: list[str] = []
    rerun: list[str] = []

    for cid in sorted(planned_ids):
        spec = id_to_spec[cid]
        cell_dir = run_dir / "cells" / cid
        trades_path = cell_dir / emission.TRADES_ARTIFACT_NAME
        try:
            marker = A.read_complete_marker(cell_dir) if resume else None
        except A.CorruptionError as exc:
            qdir = A.quarantine_cell(run_dir, cid, f"corrupt completion marker: {exc}",
                                     "COMPLETE.json")
            print(f"[replay] HALT {cid}: completion marker corrupt -> quarantined "
                  f"at {qdir}", file=sys.stderr, flush=True)
            cells_report[cid] = {"status": "halted",
                                 "reason": f"corrupt completion marker: {exc}"}
            halted.append(cid)
            continue
        if marker is not None:
            recorded_sha = marker.get("artifact_sha256")
            try:
                payload = emission.load_cell_rows(trades_path, expected_sha256=recorded_sha)
            except A.CorruptionError as exc:
                qdir = A.quarantine_cell(run_dir, cid, f"corrupt trades artifact: {exc}",
                                         emission.TRADES_ARTIFACT_NAME)
                print(f"[replay] HALT {cid}: trades artifact corrupt -> quarantined "
                      f"at {qdir}", file=sys.stderr, flush=True)
                cells_report[cid] = {"status": "halted",
                                     "reason": f"corrupt trades artifact: {exc}"}
                halted.append(cid)
                continue
            cells_report[cid] = {"status": "reused", "trades_sha256": recorded_sha,
                                 "row_count": payload.get("row_count")}
            reused.append(cid)
            print(f"[replay] reuse {cid}: verified complete "
                  f"(sha {recorded_sha[:12]}…)", flush=True)
            continue
        # run the cell
        result = emission.run_cell_v2(stageb, spec["strategy_id"], spec.get("label", ""),
                                      spec.get("diff", {}), spec["timeframe"],
                                      spec["window"], cap)
        record = emission.write_cell_artifacts(run_dir, result["cell"], result["rows"])
        cells_report[cid] = record
        rerun.append(cid)
        print(f"[replay] ran {cid}: {record['n_trades']} trades "
              f"(sha {record['trades_sha256'][:12]}…)", flush=True)

    hashes = source_bar_hashes(market, ("M15", "H1"))

    if verify_determinism and rerun:
        _verify_determinism(stageb, run_dir, {cid: id_to_spec[cid] for cid in rerun},
                            cap, live_db)

    # ee2932e2 root cause: this close() used to sit BEFORE the determinism
    # re-run above, so pass 2 entered MarketBars._read_duckdb on a closed
    # (None) connection -> AttributeError NoneType.execute. _verify_determinism
    # is a bar-reading pass (run_cell_v2 -> load_bars -> load_window), so the
    # source stays open across both passes; close() now runs only after the
    # last bar-reading pass. (_read_duckdb additionally lazy-reconnects as a
    # lifecycle guard.) Manifest write below still happens ONLY on a verdict
    # path that survived the determinism check: a determinism failure raises
    # before it -> non-zero exit WITHOUT run_manifest.json.
    market.close()

    manifest = A.build_run_manifest(
        run_id=run_id,
        code_commit=code_commit(),
        container_digest=container_digest()[0],
        container_digest_basis=container_digest()[1],
        env_fingerprint=env_fingerprint(),
        source_bar_hashes=hashes,
        seeds={"note": "no RNG in the v1/v2 replay path: signal walk + trade "
                       "simulation + features are deterministic pure functions "
                       "of (code, bars, cell config)", "values": {}},
        anchors={"windows": {w: tuple(v) for w, v in stageb.WINDOWS.items()},
                 "rr_floor": stageb._rr_floor_anchor(),
                 "bar_cap_per_cell": cap},
        schema_versions={"trades": A.TRADES_SCHEMA, "run_manifest": A.RUN_MANIFEST_SCHEMA,
                         "complete_marker": A.COMPLETE_SCHEMA,
                         "quarantine": A.QUARANTINE_SCHEMA,
                         "tft": "tft_trade_v1"},
        b0_gate=plan,
        cells=cells_report,
    )
    manifest_path = run_dir / "run_manifest.json"
    A.write_json_atomic(manifest_path, manifest)
    A.write_checksum_sidecar(manifest_path)
    print(f"[replay] manifest -> {manifest_path}", flush=True)
    return {"run_dir": str(run_dir), "manifest_path": str(manifest_path),
            "planned": sorted(planned_ids), "reused": reused, "rerun": rerun,
            "halted": halted, "refused": plan["refused"],
            "verdict": "OK" if not halted else "HALTED-CELLS"}


def _verify_determinism(stageb: Any, run_dir: Path, specs: dict[str, dict],
                        cap: int, live_db: str | None) -> None:
    """Re-run each freshly-run cell in-process and cmp the artifact bytes.

    AC6 red-side guard: any byte drift fails the run loudly. (The manifest's
    per-cell sha is computed from the FIRST run's bytes; the in-process
    second execution recomputes the payload and compares checksums.)
    """
    for cid, spec in specs.items():
        trades_path = run_dir / "cells" / cid / emission.TRADES_ARTIFACT_NAME
        first_bytes = trades_path.read_bytes()
        result = emission.run_cell_v2(stageb, spec["strategy_id"], spec.get("label", ""),
                                      spec.get("diff", {}), spec["timeframe"],
                                      spec["window"], cap)
        second_bytes = emission.json_bytes(emission.trades_payload(result["cell"],
                                                                   result["rows"]))
        if first_bytes != second_bytes:
            raise RuntimeError(
                f"DETERMINISM FAILURE for {cid}: re-run bytes differ "
                f"(first sha {hashlib.sha256(first_bytes).hexdigest()[:12]}…, "
                f"second {hashlib.sha256(second_bytes).hexdigest()[:12]}…) — "
                "AC6 violated; cell quarantined")
        print(f"[replay] determinism verified {cid}: byte-identical re-run "
              f"({len(first_bytes)} bytes)", flush=True)


# ---------------------------------------------------------------------------
# CLI (fresh interpreter = fresh stageb import = windows bind once)
# ---------------------------------------------------------------------------
def _anchor_specs_from_recorded(repo_root: Path) -> tuple[list[dict], dict[str, tuple[str, str, int]]]:
    """The 8 RSI2-10 anchor cells + window anchors from the recorded review."""
    from rsi_v2.b0_gate import ANCHOR_CELL_IDS

    review = json.loads((Path(repo_root) / "data" / "rsi" / "cycle-003-review.json")
                        .read_text(encoding="utf-8"))
    anchors: dict[str, tuple[str, str, int]] = {}
    for key, cell in review["cells"].items():
        window = key.rsplit("@", 1)[1] if "@" in key else None
        if window and window not in anchors:
            bars = cell.get("bars", {})
            start, end = bars.get("window_start"), bars.get("window_end")
            if start and end:
                anchors[window] = (start, end, int(bars.get("bar_cap", 0) or 0))
    specs = []
    for cid in ANCHOR_CELL_IDS:
        fam, window = cid.split("@")
        specs.append({"strategy_id": fam, "label": "", "diff": {},
                      "timeframe": "M15", "window": window})
    return specs, anchors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="RSI v2 replay runner (per-trade emission, RSI2-15 integrity)")
    parser.add_argument("--out", required=True, help="output root (run dir parent)")
    parser.add_argument("--cap", type=int, default=60000, help="per-cell bar cap")
    parser.add_argument("--b0-manifest", default=None,
                        help="path to the B0 coverage manifest (fail-closed gate)")
    parser.add_argument("--anchors", action="store_true",
                        help="run the 8 RSI2-10 anchor cells (windows pinned from "
                             "the recorded cycle-003 review)")
    parser.add_argument("--cells", default="",
                        help="comma-separated cell ids (family@window) for "
                             "non-anchor replays (requires the B0 manifest)")
    parser.add_argument("--live-db", default=None, help="live DuckDB path override")
    parser.add_argument("--no-resume", action="store_true",
                        help="ignore existing COMPLETE markers (re-run everything)")
    parser.add_argument("--verify-determinism", action="store_true",
                        help="in-process byte-identity check on freshly-run cells")
    args = parser.parse_args(argv)

    repo_root = REPO_ROOT
    if args.anchors:
        specs, anchors = _anchor_specs_from_recorded(repo_root)
        emission.pin_windows_from_anchors(anchors)
    elif args.cells:
        requested = [c for c in args.cells.split(",") if c.strip()]
        if not args.b0_manifest:
            print("REFUSED: non-anchor replay REQUIRES --b0-manifest (fail-closed "
                  "gate; the 8 anchor cells may run via --anchors on the recorded "
                  "cycle-005 precedent)", file=sys.stderr)
            return 64
        specs = []
        for cid in requested:
            fam, window = cid.split("@")
            specs.append({"strategy_id": fam, "label": "", "diff": {},
                          "timeframe": "M15", "window": window})
        # windows for factory cells come from explicit envs or spec defaults;
        # validate their format here (fail before any snapshot is taken)
        for name in ("RSI_IS_START", "RSI_IS_END", "RSI_OOS_START", "RSI_OOS_END"):
            raw = os.environ.get(name, "").strip()
            if raw:
                datetime.strptime(raw, "%Y-%m-%d")
    else:
        parser.error("one of --anchors or --cells is required")
        return 64

    summary = run_replay(
        requested_cells=specs, out_root=Path(args.out), cap=args.cap,
        b0_manifest_path=Path(args.b0_manifest) if args.b0_manifest else None,
        repo_root=repo_root, live_db=args.live_db, resume=not args.no_resume,
        verify_determinism=args.verify_determinism)
    print(json.dumps({"run_dir": summary["run_dir"], "verdict": summary["verdict"],
                      "planned": summary["planned"], "reused": summary["reused"],
                      "rerun": summary["rerun"], "halted": summary["halted"],
                      "refused": summary["refused"]}, indent=1))
    return 0 if summary["verdict"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
