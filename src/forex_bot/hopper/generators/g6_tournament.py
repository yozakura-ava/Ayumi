"""G6 — Tournament Re-combiner (grid EMITTER, design G-batch 2-G6).

Recombines wave receipts + survivor families into
``run_fanout.py``-compatible expansion grids with PINNED seeds, feeding
the Wednesday 900+ cell path. This is an emitter, NOT a scorer and NOT a
new search engine (design review memo ``docs/audits/
ayumi-hopper-design-review-2026-11.md`` §3/§4; FORBIDDEN-duplicates rule
F3 — shipped ``src/forex_bot/hopper/`` modules and the shipped
``scripts/factory/`` emitters are imported, never re-implemented).

Recombination inputs (all pinned, digested into the emitted grid):
  * wave receipts ``data/hopper-queue/receipts/*.json`` — every
    ``gates.ftmo_qualified_ids`` entry whose id carries a wave-5 family
    slug prefix (dc-rsi / kz-adx / sq-vol) counts toward that family's
    survivor standings; other prefixes are reported under ``unmatched``
    and never sampled (their axes live in other catalogs);
  * ``data/factory/g6_survivor_manifest.json`` — pins the wave-2 funnel
    report's survivor families (dc-rsi ×16, kz-adx ×16, sq-vol ×9) whose
    candidate artifacts were purged; merged additively.

Tournament allocation: Hamilton largest-remainder apportionment of
``--n`` across survivor families weighted by standings+1 (Laplace
smoothing); zero-evidence families are excluded. Per-family candidates
are drawn with ``random.Random(f"{seed}:{family_slug}:{symbol}")`` over
``scripts/factory/random_search.py``'s ``RANDOM_AXES`` bounds (int/float
per the shipped sampler's grid.axes contract), geometry/anchor from the
wave-5 catalog templates.

Determinism (AC3): the grid bytes are a pure function of (receipt bytes,
manifest bytes, seed, symbol, n) — no wall-clock fields; each consumed
input's sha256 is recorded in ``grid_math.source_receipts``. Re-running
with the same pinned inputs re-produces byte-identical output.

Symbol discipline (AC1/AC2): the grid carries an explicit top-level
``symbol``; the companion queue envelope repeats it and the pre-write
validation gate rejects any disagreement — the regression pin for the
wave9 ``--symbol != grid symbol`` failure class (frozen/CLI symbol vs
grid symbol; see ``tests/hopper/test_fx_symbol_threading.py``).
Candidate ids embed the symbol for ALL symbols inside a g6 namespace
(``<slug>-<tf>-<sym>-g6<seed>-<ii>``), so ids are unique across symbols
by construction (card 929ae3b9 contract, tightened for g6).

Launch discipline (design §9 / memo F4): MANUAL LAUNCH ONLY — this
module registers no cron/systemd and never starts the runner itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
#: Stable module location — script/module loading and sys.path shims always
#: derive from __file__, NOT from REPO_ROOT (tests patch REPO_ROOT to a tmp
#: root for path resolution only; the shipped scripts stay where they are).
_SCRIPT_ROOT = REPO_ROOT

#: Pinned defaults (card a697eeb9 emission contract).
DEFAULT_SEED = 20261117
DEFAULT_N = 12
DEFAULT_RECEIPTS_DIR = REPO_ROOT / "data" / "hopper-queue" / "receipts"
DEFAULT_MANIFEST = REPO_ROOT / "data" / "factory" / "g6_survivor_manifest.json"
DEFAULT_DATA_DIR = "data/exports/market_bars_deep"
DEFAULT_PRIORITY = 5  # runs before the parked pending envelopes (lower first)
DEFAULT_SOURCE = "g6-tournament"

_WAVE5_SLUG_CACHE: tuple[str, ...] | None = None
_RANDOM_SEARCH_CACHE: Any = None
_CATALOG_CACHE: Any = None
_RUN_FANOUT_CACHE: Any = None


class GridRejected(ValueError):
    """Pre-write emission rejection — nothing is written to disk."""


def _load_module(unique_name: str, path: Path) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(unique_name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - path is fixed
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


def random_search():
    """Shipped seeded sampler (scripts/factory/random_search.py) — reused, never duplicated (memo F3)."""
    global _RANDOM_SEARCH_CACHE
    if _RANDOM_SEARCH_CACHE is None:
        _RANDOM_SEARCH_CACHE = _load_module(
            "g6_random_search_shim",
            _SCRIPT_ROOT / "scripts" / "factory" / "random_search.py",
        )
    return _RANDOM_SEARCH_CACHE


def catalogs():
    """Wave-5 family grids + admission constants from the shipped template catalogs."""
    global _CATALOG_CACHE
    if _CATALOG_CACHE is None:
        for _p in (str(_SCRIPT_ROOT / "src" / "forex_bot"), str(_SCRIPT_ROOT / "src")):
            if _p not in sys.path:
                sys.path.insert(0, _p)
        from forex_bot.factory.templates.catalog import (  # noqa: E402
            ADMISSION_MIN_BARS,
            ADMISSION_SOURCE_CARD,
            WF_WINDOWS,
        )
        from forex_bot.factory.templates.catalog_wave5 import (  # noqa: E402
            FAMILY_GRIDS_WAVE5,
            build_wave5_catalog,
        )

        _CATALOG_CACHE = {
            "FAMILY_GRIDS_WAVE5": FAMILY_GRIDS_WAVE5,
            "build_wave5_catalog": build_wave5_catalog,
            "ADMISSION_MIN_BARS": ADMISSION_MIN_BARS,
            "ADMISSION_SOURCE_CARD": ADMISSION_SOURCE_CARD,
            "WF_WINDOWS": WF_WINDOWS,
        }
    return _CATALOG_CACHE


def run_fanout():
    """Shipped fanout runner module — the authority for symbol resolution (lazy: heavy import)."""
    global _RUN_FANOUT_CACHE
    if _RUN_FANOUT_CACHE is None:
        _RUN_FANOUT_CACHE = _load_module(
            "g6_run_fanout_shim", _SCRIPT_ROOT / "scripts" / "factory" / "run_fanout.py"
        )
    return _RUN_FANOUT_CACHE


def wave5_family_slugs() -> tuple[str, ...]:
    global _WAVE5_SLUG_CACHE
    if _WAVE5_SLUG_CACHE is None:
        _WAVE5_SLUG_CACHE = tuple(
            sorted(g.family_slug for g in catalogs()["FAMILY_GRIDS_WAVE5"].values())
        )
    return _WAVE5_SLUG_CACHE


def family_slug_of(candidate_id: str) -> str | None:
    """Longest wave-5 slug prefix match (dc-rsi-… / kz-adx-… / sq-vol-…), else None."""
    for slug in sorted(wave5_family_slugs(), key=len, reverse=True):
        if candidate_id.startswith(slug + "-"):
            return slug
    return None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------- survivor standings ----------------


def read_standings(
    receipts_dir: Path | str = DEFAULT_RECEIPTS_DIR,
    manifest_path: Path | str | None = DEFAULT_MANIFEST,
) -> dict:
    """Recombine wave receipts + the pinned survivor manifest into family standings.

    Fail-loud on malformed receipts/manifest or unknown manifest families —
    pinned inputs must parse; there is no silent zero-standings fallback.
    """
    cats = catalogs()
    slugs = wave5_family_slugs()
    by_family: dict[str, int] = {slug: 0 for slug in slugs}
    unmatched: dict[str, int] = {}
    sources: list[dict] = []

    receipts_dir = Path(receipts_dir)
    for rp in sorted(receipts_dir.glob("*.json")):
        try:
            receipt = json.loads(rp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise GridRejected(f"malformed receipt {rp.name}: {exc}") from None
        ids = (receipt.get("gates") or {}).get("ftmo_qualified_ids") or []
        unique_ids = list(dict.fromkeys(str(i) for i in ids))  # dedupe, keep order
        for cid in unique_ids:
            slug = family_slug_of(cid)
            if slug is None:
                unmatched[cid] = unmatched.get(cid, 0) + 1
            else:
                by_family[slug] += 1
        sources.append(
            {
                "kind": "receipt",
                "path": str(rp.relative_to(REPO_ROOT))
                if rp.is_relative_to(REPO_ROOT)
                else str(rp),
                "sha256": _sha256_file(rp),
                "qualified_ids": len(unique_ids),
            }
        )

    if manifest_path is not None:
        manifest_path = Path(manifest_path)
        if not manifest_path.is_file():
            raise GridRejected(f"survivor manifest not found: {manifest_path}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise GridRejected(f"malformed survivor manifest: {exc}") from None
        survivors = manifest.get("survivors_by_family") or {}
        for slug, count in survivors.items():
            if slug not in by_family:
                raise GridRejected(
                    f"manifest names unknown family {slug!r}; wave-5 families: {list(by_family)}"
                )
            by_family[slug] += int(count)
        sources.append(
            {
                "kind": "manifest",
                "path": str(manifest_path.relative_to(REPO_ROOT))
                if manifest_path.is_relative_to(REPO_ROOT)
                else str(manifest_path),
                "sha256": _sha256_file(manifest_path),
                "survivors_by_family": dict(survivors),
            }
        )

    return {
        "by_family": dict(by_family),
        "unmatched": dict(sorted(unmatched.items())),
        "unmatched_total": sum(unmatched.values()),
        "sources": sources,
    }


# ---------------- tournament allocation ----------------


def allocate(standings_by_family: dict[str, int], n: int) -> dict[str, int]:
    """Hamilton largest-remainder apportionment of ``n`` by standings+1 weights.

    Families with zero survivor evidence are excluded; ties on fractional
    remainder break by slug ascending. The result sums to exactly ``n``
    whenever at least one family has evidence.
    """
    eligible = {s: c for s, c in standings_by_family.items() if c > 0}
    if not eligible or n <= 0:
        raise ValueError(
            f"no survivor evidence to allocate {n} candidates across "
            f"{standings_by_family!r}"
        )
    weights = {s: c + 1 for s, c in eligible.items()}
    total = sum(weights.values())
    shares = {s: n * w / total for s, w in weights.items()}
    alloc = {s: int(shares[s]) for s in shares}
    remainder = n - sum(alloc.values())
    order = sorted(shares, key=lambda s: (-(shares[s] - alloc[s]), s))
    for s in order[:remainder]:
        alloc[s] += 1
    return alloc


# ---------------- per-family seeded sampler ----------------


def sample_family_candidates(
    family_id: str, grid: Any, symbol: str, count: int, seed: int
) -> list[dict]:
    """Draw ``count`` unique candidates for one family, bounded by random_search.RANDOM_AXES.

    Mirrors the shipped sampler's int-vs-float axis contract and dedupe
    key; ids carry the g6 namespace with the symbol embedded (AC2).
    """
    rs = random_search()
    rng = random.Random(f"{seed}:{grid.family_slug}:{symbol}")  # noqa: S311 - deterministic
    template = grid.template_factory()
    seen: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()
    out: list[dict] = []
    tries = 0
    admission_min_bars = catalogs()["ADMISSION_MIN_BARS"]
    admission_source_card = catalogs()["ADMISSION_SOURCE_CARD"]
    while len(out) < count and tries < count * 200:
        tries += 1
        tf = rng.choice(tuple(grid.timeframes))
        params: dict[str, Any] = {}
        for axis in grid.axes:
            lo, hi = rs.RANDOM_AXES[axis]
            if isinstance(grid.axes[axis][0], int) and not isinstance(grid.axes[axis][0], bool):
                params[axis] = int(round(rng.uniform(lo, hi)))
            else:
                params[axis] = round(rng.uniform(lo, hi), 1)
        key = (tf, tuple(sorted(params.items())))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "candidate_id": (
                    f"{grid.family_slug}-{tf.lower()}-{symbol.lower()}"
                    f"-g6{seed}-{len(out):02d}"
                ),
                "family": family_id,
                "family_slug": grid.family_slug,
                "timeframe": tf,
                "params": params,
                "geometry": dict(template.geometry),
                "anchor_strategy": template.anchor_strategy,
                "admission": {
                    "min_bars": admission_min_bars[tf],
                    "gated": tf == "M5",
                    "source_card": admission_source_card,
                },
            }
        )
    if len(out) < count:
        raise ValueError(
            f"G6 sample space exhausted for {grid.family_slug}: only {len(out)}/{count} unique"
        )
    return out


# ---------------- grid assembly ----------------


def build_grid(
    symbol: str,
    seed: int,
    n: int,
    standings: dict,
    spread_profile_pips: float | None = None,
) -> dict:
    """Assemble the run_fanout-compatible catalog (byte-deterministic)."""
    cats = catalogs()
    symbol = symbol.strip().upper()
    families = cats["FAMILY_GRIDS_WAVE5"]
    slug_to_fid = {g.family_slug: fid for fid, g in families.items()}
    alloc = allocate(standings["by_family"], n)
    candidates: list[dict] = []
    per_family: dict[str, int] = {}
    for slug in sorted(alloc):
        count = alloc[slug]
        if count <= 0:
            continue
        fid = slug_to_fid[slug]
        drawn = sample_family_candidates(fid, families[fid], symbol, count, seed)
        per_family[slug] = len(drawn)
        candidates.extend(drawn)

    ids = [c["candidate_id"] for c in candidates]
    if len(set(ids)) != len(ids):  # defensive AC2 within-symbol check
        raise GridRejected("candidate id collision within the emitted grid")

    grid = {
        "version": f"g6_tournament_seed{seed}",
        "symbol": symbol,
        "grid_math": {
            "bounding_rule": (
                "G6 tournament re-combiner: Hamilton largest-remainder allocation "
                "across wave-5 survivor families by receipt+manifest standings, "
                "per-family seeded draws bounded by random_search.RANDOM_AXES, "
                "deduplicated; byte-identical from (input digests, seed, symbol, n)"
            ),
            "seed": seed,
            "sampled_axes": {k: list(v) for k, v in random_search().RANDOM_AXES.items()},
            "survivor_standings": standings,
            "family_allocation": dict(sorted(per_family.items())),
            "family_count": len(per_family),
            "candidate_count": len(candidates),
            "candidate_count_band": None,
            "distinct_config_count": len(candidates),
            "duplicate_configs_dropped": 0,
            "unique_configs_enforced": True,
            "walk_forward_windows": cats["WF_WINDOWS"],
            "total_trials": len(candidates) * cats["WF_WINDOWS"],
            "trial_budget_ceiling": None,
            "spread_profile_pips": spread_profile_pips,
        },
        "admission_rules": cats["build_wave5_catalog"]()["admission_rules"],
        "candidates": candidates,
    }
    return grid


# ---------------- envelope ----------------


def default_wave_id(symbol: str, seed: int) -> str:
    return f"g6-tournament-{symbol.strip().lower()}-seed{seed}"


def build_envelope(
    symbol: str,
    seed: int,
    grid_rel_path: str,
    data_dir: str = DEFAULT_DATA_DIR,
    wave_id: str | None = None,
    priority: int = DEFAULT_PRIORITY,
    source: str = DEFAULT_SOURCE,
    notes: str | None = None,
) -> dict:
    """Queue envelope per data/hopper-queue/FORMAT.md (deterministic: no created_at)."""
    symbol = symbol.strip().upper()
    return {
        "wave_id": wave_id or default_wave_id(symbol, seed),
        "grid": {"path": grid_rel_path},
        "data_dir": data_dir,
        "symbol": symbol,
        "priority": priority,
        "source": source,
        "notes": notes
        or (
            "G6 tournament re-combiner emission (card a697eeb9): survivor families "
            "recombined from hopper receipts + data/factory/g6_survivor_manifest.json, "
            "pinned seed."
        ),
    }


# ---------------- pre-write validation gate ----------------


def validate_emission(grid: dict, envelope: dict, fanout: Any | None = None) -> list[str]:
    """Dict-level emission checks; returns error strings (empty list = clean).

    Regression-pins the wave9 ``--symbol != grid symbol`` failure class:
    envelope symbol must equal the grid symbol, and the grid symbol must
    resolve through the shipped fanout pip/ATR tables (fail-loud unknown).
    """
    errors: list[str] = []
    fanout = fanout or run_fanout()

    grid_symbol = str(grid.get("symbol") or "")
    if not grid_symbol:
        errors.append("grid missing top-level symbol")
    envelope_symbol = envelope.get("symbol")
    if envelope_symbol != grid_symbol:
        errors.append(
            "symbol mismatch: envelope symbol "
            f"{envelope_symbol!r} != grid symbol {grid_symbol!r} "
            "(wave9 '--symbol != grid symbol' failure class)"
        )
    try:
        resolved = fanout.resolve_symbol(grid)
        if resolved != grid_symbol:
            errors.append(f"fanout resolved symbol {resolved!r} != grid symbol {grid_symbol!r}")
    except SystemExit:
        errors.append(
            f"grid symbol {grid_symbol!r} not known to run_fanout pip/ATR tables (fail-loud)"
        )

    candidates = grid.get("candidates") or []
    math = grid.get("grid_math") or {}
    if math.get("candidate_count") != len(candidates):
        errors.append(
            f"grid_math.candidate_count {math.get('candidate_count')} != "
            f"len(candidates) {len(candidates)} (fanout FATAL check)"
        )
    ids = [str(c.get("candidate_id")) for c in candidates]
    if len(set(ids)) != len(ids):
        errors.append("candidate ids not unique within the grid")
    if grid_symbol:
        token = f"-{grid_symbol.lower()}-g6"
        for cid in ids:
            if token not in cid:
                errors.append(f"candidate id {cid!r} does not embed grid symbol {grid_symbol}")

    wave_id = str(envelope.get("wave_id") or "")
    if not wave_id or not re.fullmatch(r"[A-Za-z0-9_-]+", wave_id):
        errors.append(f"wave_id must be a slug ([A-Za-z0-9_-]): {wave_id!r}")

    data_dir = str(envelope.get("data_dir") or "")
    if not data_dir or not (REPO_ROOT / data_dir).is_dir():
        errors.append(f"data_dir not found under repo root: {data_dir!r}")

    return errors


# ---------------- emission (write path) ----------------


def _grid_json_bytes(grid: dict) -> bytes:
    return (json.dumps(grid, indent=2, sort_keys=False) + "\n").encode("utf-8")


def emit(
    symbol: str,
    *,
    seed: int = DEFAULT_SEED,
    n: int = DEFAULT_N,
    receipts_dir: Path | str = DEFAULT_RECEIPTS_DIR,
    manifest_path: Path | str | None = DEFAULT_MANIFEST,
    grid_out: Path | str | None = None,
    envelope_out: Path | str | None = None,
    data_dir: str = DEFAULT_DATA_DIR,
    wave_id: str | None = None,
    priority: int = DEFAULT_PRIORITY,
    source: str = DEFAULT_SOURCE,
    spread_profile_pips: float | None = None,
    notes: str | None = None,
    root: Path = REPO_ROOT,
) -> dict:
    """Emit the grid (and optional queue envelope). Rejected emissions write nothing."""
    symbol = symbol.strip().upper()
    root = Path(root)

    standings = read_standings(receipts_dir, manifest_path)
    grid = build_grid(symbol, seed, n, standings, spread_profile_pips)
    envelope_grid_path = Path(grid_out) if grid_out else None
    if envelope_grid_path is None:
        envelope_grid_path = root / "data" / "hopper-queue" / "grids" / (
            f"g6_tournament_{symbol.lower()}_seed{seed}_grid.json"
        )
    # Provisional envelope for the path-free emission checks (symbol
    # consistency, ids, counts). The queue envelope — with its FORMAT.md
    # repo-relative grid path and the shipped validate_entry pass — is only
    # built when an envelope is actually requested.
    envelope = build_envelope(
        symbol, seed, str(envelope_grid_path), data_dir=data_dir, wave_id=wave_id,
        priority=priority, source=source, notes=notes,
    )

    # Pre-write gate (emit_template_grid 7be928ff r1 pattern): a rejected
    # emission must never reach disk.
    errors = validate_emission(grid, envelope)
    if errors:
        raise GridRejected("emission rejected pre-write:\n- " + "\n- ".join(errors))

    envelope_grid_path.parent.mkdir(parents=True, exist_ok=True)
    envelope_grid_path.write_bytes(_grid_json_bytes(grid))

    envelope_path = None
    if envelope_out is not None:
        try:
            grid_rel = str(envelope_grid_path.relative_to(root))
        except ValueError:
            envelope_grid_path.unlink(missing_ok=True)
            raise GridRejected(
                "grid_out must live under the repo root when an envelope is "
                "emitted (FORMAT.md requires repo-relative grid paths)"
            ) from None
        envelope = build_envelope(
            symbol, seed, grid_rel, data_dir=data_dir, wave_id=wave_id,
            priority=priority, source=source, notes=notes,
        )
        # Shipped envelope contract (runner.validate_entry), grid on disk.
        from forex_bot.hopper import runner as hopper_runner  # noqa: E402 - local shim

        entry_err = hopper_runner.validate_entry(envelope)
        if entry_err:
            envelope_grid_path.unlink(missing_ok=True)  # rejected — leave nothing behind
            raise GridRejected(f"emission rejected by runner.validate_entry: {entry_err}")
        envelope_path = Path(envelope_out)
        envelope_path.parent.mkdir(parents=True, exist_ok=True)
        envelope_path.write_text(json.dumps(envelope, indent=2) + "\n", encoding="utf-8")

    return {
        "wave_id": envelope["wave_id"],
        "symbol": symbol,
        "seed": seed,
        "grid_path": str(envelope_grid_path),
        "envelope_path": str(envelope_path) if envelope_path else None,
        "candidate_count": len(grid["candidates"]),
        "family_allocation": grid["grid_math"]["family_allocation"],
        "survivor_standings": standings["by_family"],
        "unmatched_total": standings["unmatched_total"],
    }


# ---------------- CLI ----------------


def add_emit_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--symbol", required=True, help="grid symbol (e.g. EURUSD; fail-loud unknown)")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED, help="pinned RNG seed")
    ap.add_argument("--n", type=int, default=DEFAULT_N, help="candidates to emit")
    ap.add_argument("--receipts-dir", default=str(DEFAULT_RECEIPTS_DIR))
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST),
                    help="pinned survivor manifest (empty string disables)")
    ap.add_argument("--grid-out", default=None, help="grid JSON path (default: queue grids dir)")
    ap.add_argument("--envelope-out", default=None,
                    help="queue envelope path (omit to emit the grid only)")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--wave-id", default=None, help=f"default: {default_wave_id('SYM', DEFAULT_SEED)}")
    ap.add_argument("--priority", type=int, default=DEFAULT_PRIORITY)
    ap.add_argument("--spread-profile-pips", type=float, default=None)
    ap.add_argument("--json", action="store_true", help="machine-readable summary")


def cmd_emit_grid(args: argparse.Namespace) -> int:
    report = emit(
        args.symbol,
        seed=args.seed,
        n=args.n,
        receipts_dir=Path(args.receipts_dir),
        manifest_path=Path(args.manifest) if args.manifest else None,
        grid_out=Path(args.grid_out) if args.grid_out else None,
        envelope_out=Path(args.envelope_out) if args.envelope_out else None,
        data_dir=args.data_dir,
        wave_id=args.wave_id,
        priority=args.priority,
        spread_profile_pips=args.spread_profile_pips,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        alloc = ", ".join(f"{k}={v}" for k, v in report["family_allocation"].items())
        print(
            f"G6 grid: {report['candidate_count']} candidates "
            f"(seed {report['seed']}, symbol {report['symbol']}; allocation {alloc}) "
            f"-> {report['grid_path']}"
        )
        if report["envelope_path"]:
            print(f"G6 envelope: {report['envelope_path']} (wave_id {report['wave_id']})")
        if report["unmatched_total"]:
            print(
                f"G6 standings: {report['unmatched_total']} qualified ids outside the "
                "wave-5 families reported under grid_math.survivor_standings.unmatched"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_emit_arguments(ap)
    args = ap.parse_args(argv)
    return cmd_emit_grid(args)


if __name__ == "__main__":
    raise SystemExit(main())
