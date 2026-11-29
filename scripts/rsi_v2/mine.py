#!/usr/bin/env python3
"""mine.py — B2 mining CLI (thin wrapper; design §2).

Pipelines one tft_trade_v1 table through partitions -> mining -> calibration
-> profile, records the batch's discovery spans in the shared partition
registry, and writes ayumi-rsi-profile-v1. Reads the TFT ONLY through
rsi_v2.contract (no schema bypass). Writes: the profile artifact + the
partition registry — never anything the factory consumes.

    python3 scripts/rsi_v2/mine.py --tft-dir <dir> --out-dir <dir> \
        [--seed 20261124] [--n-permutations 10000] [--cohort-mode family-pool] \
        [--cohort-min 100] [--split-min 30] [--registry data/rsi/partition_registry.json] \
        [--code-commit <sha>]

Determinism: identical inputs + envs -> byte-identical profile BODY
(created_utc lives in the header only; NFR-1).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import calibration as CAL  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import mining as M  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402
from rsi_v2 import profile as PROF  # noqa: E402
from rsi_v2.features import PROVENANCE_KEYS  # noqa: E402


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO,
                              capture_output=True, text=True,
                              timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RSI v2 B2 mining job (RSI2-5)")
    ap.add_argument("--tft-dir", required=True, help="tft_trade_v1 table dir")
    ap.add_argument("--out-dir", required=True, help="profile output dir")
    ap.add_argument("--seed", type=int, default=20261124)
    ap.add_argument("--n-permutations", type=int, default=10_000,
                    help="seeded permutation draws (RSI2-14 floor 1000; "
                         "default 10000)")
    ap.add_argument("--cohort-mode", default="family-pool",
                    choices=("family-pool", "cell", "symbol"))
    ap.add_argument("--cohort-min", type=int, default=100)
    ap.add_argument("--split-min", type=int, default=30)
    ap.add_argument("--registry", default=str(REPO / "data/rsi/partition_registry.json"))
    ap.add_argument("--code-commit", default=None)
    args = ap.parse_args(argv)

    tft_dir = Path(args.tft_dir)
    header = C.open_tft(tft_dir)  # loud on schema/coverage drift
    rows = list(C.iter_rows(tft_dir))

    config = {
        "cohort_mode": args.cohort_mode,
        "cohort_min_trades": args.cohort_min,
        "split_min_trades": args.split_min,
        "n_permutations": args.n_permutations,
        "exact_max_space": 100_000,
        "alpha_familywise": 0.05,
        "seed": args.seed,
        "split_axes": list(PROVENANCE_KEYS),
    }
    code_commit = args.code_commit or _git_commit()
    batch = CAL.batch_id(tft_header_sha256=A.sha256_file(tft_dir / C.TFT_HEADER_NAME),
                         config=config, seed=args.seed, code_commit=code_commit)

    mining_out = M.aggregate(rows, header, M.MiningConfig(
        cohort_mode=args.cohort_mode, cohort_min_trades=args.cohort_min,
        split_min_trades=args.split_min))

    cohort_rows: dict[str, list[dict]] = {}
    for r in rows:
        cohort_rows.setdefault(
            P.cohort_key(r, args.cohort_mode), []).append(r)
    calibration_out = CAL.run(
        mining_out["splits"], cohort_rows, seed=args.seed,
        n_perm=args.n_permutations)

    # discovery partitions -> shared registry (append-only, hash-immutability)
    units = P.discovery_units(rows, header, cohort_mode=args.cohort_mode)
    registry = P.load_registry(Path(args.registry))
    record_hashes: dict[str, str] = {}
    for unit in units:
        rec = P.record_discovery(registry, unit, batch)
        record_hashes[unit["cohort"]] = rec["record_sha256"]
    P.save_registry(registry, Path(args.registry))

    path = PROF.write(
        out_dir=Path(args.out_dir), batch=batch, code_commit=code_commit,
        tft_dir=tft_dir, tft_header=header, config=config,
        mining_out=mining_out, calibration_out=calibration_out,
        discovery_units=units, registry_record_hashes=record_hashes)

    profile = PROF.read_profile(path)
    n_pass = len(set(profile["ranked_losers"] + profile["ranked_survivors"]))
    print(json.dumps({
        "batch_id": batch,
        "profile": str(path),
        "splits_enumerated": len(mining_out["splits"]),
        "calibration_passing": n_pass,
        "quarantined": len(calibration_out["quarantined"]),
        "registry": str(args.registry),
        "homogeneous_corpse": profile["homogeneous_corpse"] is not None,
    }, sort_keys=True))
    return 0  # zero-pass (homogeneous corpse) is a VALID outcome, not an error


if __name__ == "__main__":
    raise SystemExit(main())
