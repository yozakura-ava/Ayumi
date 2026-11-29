"""Null calibration: permutation/exact null + family-wise max-T (B2-2, §6).

RSI2-14: "a mined split may enter the backlog only if its permutation null
(within its mining batch, ≥1000 permutations or exact where computable)
gives family-wise p < 0.05."

Mechanics (design §6, binding):
* **Batch** = one mine.py run (batch_id = content hash of {tft header
  sha256, config, seed, code commit}).
* **Family** = ALL splits enumerated in the batch — every cohort, every
  feature group, both directions (Q6 ruling: whole-batch, most
  conservative).
* **Test statistic** T = mean_r(split) − mean_r(complement within cohort);
  permutation null by relabeling split membership WITHIN the cohort with
  split sizes fixed (exact-under-H₀ exchangeability). One shuffle per draw
  index per cohort; a running prefix sum makes each draw O(n + groups).
* **Permutations**: default n_perm = 10,000 (spec floor 1,000; dispatch
  hard constraint ≥10k), stdlib ``random.Random(seed)`` — version-stable
  for NFR-1 byte-identity. Cohort streams are seeded ``f"{seed}/{cohort}"``
  (stable across interpreters; ``hash()`` is NOT used — it is salted).
* **Exact mode**: when C(n_cohort, n_split) ≤ exact_max_space the per-split
  p is additionally computed by full enumeration (``p_exact``), reported
  alongside; family-wise p always comes from the seeded max-T permutations
  (exact joint max-T enumeration is combinatorially prohibitive for pooled
  cohorts — "exact where computable" is honored per-statistic).
* **Family-wise correction**: free-step max-|T| — for each draw, record the
  family max |T|; a split's family-wise p = share of draws whose family
  max |T| ≥ its observed |T|. Gate: p_familywise < alpha STRICTLY.
* Failing splits are listed for quarantine (profile.quarantined[] + intake
  reask discipline) — never silently dropped.
"""

from __future__ import annotations

import hashlib
import json
import random
from itertools import combinations
from math import comb
from typing import Any

from rsi_v2 import mining as M


class CalibrationError(RuntimeError):
    """Loud calibration-input violation."""


def batch_id(*, tft_header_sha256: str, config: dict[str, Any], seed: int,
             code_commit: str) -> str:
    """Content hash of {tft header sha, config, seed, code commit} (§6)."""
    payload = json.dumps({
        "tft_header_sha256": tft_header_sha256,
        "config": config,
        "seed": seed,
        "code_commit": code_commit,
    }, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _mean(xs) -> float:
    return sum(xs) / len(xs)


def run(splits: list[dict[str, Any]],
        cohort_rows: dict[str, list[dict[str, Any]]], *, seed: int,
        n_perm: int = 10_000, exact_max_space: int = 100_000,
        alpha: float = 0.05) -> dict[str, Any]:
    """Calibrate every enumerated split against the batch permutation null
    (production entry: n_perm >= 1000, spec floor; CLI default 10,000)."""
    if n_perm < 1000:
        raise CalibrationError(
            f"n_perm={n_perm} below the RSI2-14 floor of 1000 — production "
            "batches run >= 10000 seeded draws (unit fixtures use "
            "run_fixture with an explicit small draw count)")
    return _run(splits, cohort_rows, seed=seed, n_perm=n_perm,
                exact_max_space=exact_max_space, alpha=alpha)


def run_fixture(splits: list[dict[str, Any]],
                cohort_rows: dict[str, list[dict[str, Any]]], *, seed: int,
                n_perm: int, exact_max_space: int = 100_000,
                alpha: float = 0.05) -> dict[str, Any]:
    """Unit-test entry with an explicit small draw count (identical
    mechanics; NOT reachable from the CLI, which pins >= 10000)."""
    if n_perm >= 1000 or n_perm < 1:
        raise CalibrationError(
            "run_fixture is for 1 <= n_perm < 1000 unit fixtures; use run() "
            "for real batches")
    return _run(splits, cohort_rows, seed=seed, n_perm=n_perm,
                exact_max_space=exact_max_space, alpha=alpha)


def _run(splits: list[dict[str, Any]],
         cohort_rows: dict[str, list[dict[str, Any]]], *, seed: int,
         n_perm: int, exact_max_space: int, alpha: float) -> dict[str, Any]:
    # -- group membership per cohort, in mining's enumeration order ---------
    cohort_groups: dict[str, list[tuple[tuple[str, Any], int]]] = {}
    for cohort in sorted(cohort_rows):
        rows = cohort_rows[cohort]
        axes = sorted({s["feature_group"] for s in splits if s["cohort"] == cohort})
        groups: list[tuple[tuple[str, Any], int]] = []
        for axis in axes:
            vg = M.value_groups(rows, axis)
            for value in sorted(vg, key=lambda v: str(v)):
                # group size comes from the split RECORD's n (both direction
                # records share it) — not a record count
                rec = next((s for s in splits if s["cohort"] == cohort
                            and s["feature_group"] == axis
                            and s["value"] == value), None)
                if rec is not None:
                    groups.append(((axis, value), rec["n"]))
        cohort_groups[cohort] = groups

    # -- observed statistics (both directions share the two-sided stat) -----
    obs: dict[tuple[str, tuple[str, Any]], float] = {}
    for cohort, groups in cohort_groups.items():
        rows_c = cohort_rows[cohort]
        rs_all = [float(r["outcome_r"]) for r in rows_c]
        total_all = sum(rs_all)
        n_cohort = len(rs_all)
        group_map = M.value_group_map(rows_c, [g[0][0] for g in groups])
        for (axis, value), k in groups:
            rs = [float(r["outcome_r"]) for r in group_map[(axis, value)]]
            if len(rs) != k:
                raise CalibrationError(
                    f"cohort {cohort}: group {(axis, value)!r} has {len(rs)} "
                    f"rows but its split records say {k} — mining/calibration "
                    "disagreement (refusing)")
            # T_obs = mean(split) − mean(complement within the cohort)
            mean_comp = (total_all - sum(rs)) / (n_cohort - k)
            obs[(cohort, (axis, value))] = _mean(rs) - mean_comp

    # -- permutation draws: one shuffle per draw per cohort, prefix sums ----
    family_max = [0.0] * n_perm
    draw_ts: dict[str, dict[tuple[str, Any], list[float]]] = {}
    for cohort, groups in cohort_groups.items():
        rng = random.Random(f"{seed}/{cohort}")
        rs = [float(r["outcome_r"]) for r in cohort_rows[cohort]]
        total = sum(rs)
        n_rows = len(rs)
        per_group: dict[tuple[str, Any], list[float]] = {
            g[0]: [] for g in groups}
        for _d in range(n_perm):
            shuffled = rs[:]
            rng.shuffle(shuffled)
            cum = 0.0
            prefix: list[float] = []
            for x in shuffled:
                cum += x
                prefix.append(cum)
            draw_max = 0.0
            for (axis, value), k in groups:
                t = prefix[k - 1] / k - (total - prefix[k - 1]) / (n_rows - k)
                per_group[(axis, value)].append(t)
                if abs(t) > draw_max:
                    draw_max = abs(t)
            family_max[_d] = max(family_max[_d], draw_max)
        draw_ts[cohort] = per_group

    # -- assemble per-split results ------------------------------------------
    results: dict[tuple[str, str, Any, str], dict[str, Any]] = {}
    quarantined: list[dict[str, Any]] = []
    exact_cache: dict[tuple[str, tuple[str, Any]], float | None] = {}
    for s in splits:
        cohort, axis, value, direction = (s["cohort"], s["feature_group"],
                                          s["value"], s["direction"])
        stat_key = (cohort, (axis, value))
        key = (cohort, axis, value, direction)
        if key in results:
            continue
        t_obs = obs[stat_key]
        t_draws = draw_ts[cohort][(axis, value)]
        p_raw = sum(1 for t in t_draws if abs(t) >= abs(t_obs)) / n_perm
        p_fam = sum(1 for mx in family_max if mx >= abs(t_obs)) / n_perm
        if stat_key not in exact_cache:
            exact_cache[stat_key] = _exact_p(
                cohort_rows[cohort], axis, value, stat_key, cohort_groups,
                exact_max_space, t_obs)
        calibration = "PASS" if p_fam < alpha else "FAIL"
        rec = {"p_raw": round(p_raw, 6),
               "p_exact": exact_cache[stat_key],
               "p_familywise": round(p_fam, 6),
               "calibration": calibration}
        results[key] = rec
        if calibration == "FAIL":
            quarantined.append({
                "cohort": cohort, "feature_group": axis, "value": value,
                "direction": direction,
                "reason": f"familywise p={rec['p_familywise']} >= {alpha}",
            })
    return {"n_permutations": n_perm, "seed": seed, "alpha": alpha,
            "family_size": len(results), "results": results,
            "quarantined": quarantined}


def _exact_p(rows: list[dict[str, Any]], axis: str, value: Any,
             stat_key: tuple[str, tuple[str, Any]],
             cohort_groups: dict[str, list[tuple[tuple[str, Any], int]]],
             exact_max_space: int, t_obs: float) -> float | None:
    """Full-enumeration p for ONE group when C(n, k) <= exact_max_space;
    None otherwise (reported honestly, never approximated)."""
    cohort = stat_key[0]
    n = len(rows)
    k = dict(cohort_groups[cohort])[ (axis, value) ]
    if comb(n, k) > exact_max_space:
        return None
    rs = [float(r["outcome_r"]) for r in rows]
    total = sum(rs)
    hits = 0
    for pos in combinations(range(n), k):
        s = 0.0
        for i in pos:
            s += rs[i]
        t = s / k - (total - s) / (n - k)
        if abs(t) >= abs(t_obs):
            hits += 1
    return round(hits / comb(n, k), 6)
