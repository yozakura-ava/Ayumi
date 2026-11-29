"""Candidate param-injection adapter (card 6050b7f4, milestone m2).

The 43 paper qualifiers in the consolidated paper-gate retally
(``data/bqes2/consolidated-paper-gate-retally-2026-11-17.json``) are
parameterized grid candidates — family × param-set × symbol × M5 — but the
tournament CLI could only register strategy FAMILIES as default-config
classes (``STRATEGY_CLASS_MAP`` → default ``V2Config``), so the actual
candidates were not runnable.

This module is the ingestion + resolution layer between those artifacts and
the harness's param-injection surface:

* **Card format** (the CLI contract): a JSON list of
  ``{candidate_id, strategy_class, params, symbol, timeframe}`` — params are
  taken inline, no resolution needed.
* **Consolidated-retally format** (the real artifact): a dict with
  ``combined_qualifiers_sorted_by_mean_pf_desc`` (or a bare list of) rows
  carrying ``candidate_id, family, symbol, tf`` + paper-gate stats.  Params
  are RESOLVED from the wave-run ``candidates/*.json`` files (schema
  ``fanout_candidate_v1``), which live across git worktrees (the retally's
  own provenance spans the primary tree and ``wt/36b7e91f-service``).

Family → strategy-class mapping (both v5 families admitted to the paper
gate; the map is closed — an unknown family fails loud rather than
defaulting):

* ``killzone_adx_grid_v5`` → ``kz-adx-v5`` (KillzoneAdxConfluenceStrategy)
* ``donchian_rsi_grid_v5`` → ``dc-rsi-v5`` (DonchianRsiRegimeStrategy)

Everything here is fail-loud: an unresolvable candidate, an unknown strategy
class or family, or a param key the target constructor does not accept raises
``ValueError``/``KeyError`` naming the offender — a silent default would
re-run the family default the card exists to replace.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from tournament.harness import STRATEGY_CLASS_MAP

logger = logging.getLogger("ayumi.tournament.candidates")

# retally family → STRATEGY_CLASS_MAP id.  Closed map; extend only with a
# reviewed entry (a typo here would silently run the WRONG family).
FAMILY_TO_STRATEGY_CLASS: dict[str, str] = {
    "killzone_adx_grid_v5": "kz-adx-v5",
    "donchian_rsi_grid_v5": "dc-rsi-v5",
}

_GRID_ID_RE = re.compile(
    r"^(?P<fam>[a-z-]+)-(?P<tf>m\d+)-(?P<symbol>[a-z]+)-"
    r"(?P<seed>(?:rnd|g\d+)\w*)-(?P<n>\d+)$"
)
"""Full candidate-id form: ``kz-adx-m5-usdjpy-rnd20261107-47``."""

_GRID_ID_NO_SYMBOL_RE = re.compile(
    r"^(?P<fam>[a-z-]+)-(?P<tf>m\d+)-(?:[a-z]+)-(?P<seed>(?:rnd|g\d+)\w*)-(?P<n>\d+)$"
)


def _grid_level_id(candidate_id: str) -> str:
    """Strip the symbol segment: ``kz-adx-m5-usdjpy-rnd…-47`` → ``kz-adx-m5-rnd…-47``.

    Wave dirs index candidate files under BOTH forms (per-symbol runs use the
    full id; shared grid manifests use the symbol-free id).  Ids that do not
    match either known shape are returned unchanged — resolution simply fails
    loud downstream instead of mangling an unexpected id.
    """
    m = _GRID_ID_RE.match(candidate_id)
    if m:
        return f"{m.group('fam')}-{m.group('tf')}-{m.group('seed')}-{m.group('n')}"
    return candidate_id


@dataclass
class CandidateSpec:
    """One runnable tournament candidate (card 6050b7f4 CLI contract)."""

    candidate_id: str
    strategy_class: str
    params: dict[str, float | int]
    symbol: str
    timeframe: str
    family: str | None = None
    #: Provenance of ``params``: "inline" (card format) or the wave-file path
    #: the param set was resolved from (retally format).
    params_source: str = "inline"
    #: Extra provenance carried through to scorecard meta (paper-gate stats).
    extra: dict = field(default_factory=dict)

    def meta_block(self) -> dict:
        """Scorecard-meta provenance block for this candidate."""
        return {
            "candidate_id": self.candidate_id,
            "strategy_class": self.strategy_class,
            "params_applied": dict(self.params),
            "params_source": self.params_source,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "family": self.family,
        }


# ── Wave-root discovery ──────────────────────────────────────────────────────


def _git_worktree_roots() -> list[Path]:
    """All git worktree roots of the repo this module lives in.

    Wave-run artifacts are UNTRACKED (data/), so a fresh build worktree does
    not contain them — they live in whichever checkout ran the wave.  The
    resolver therefore searches every worktree's ``data/bqes2`` (and the
    bare/detached ones are skipped like the harness resolver does).
    """
    here = Path(__file__).resolve()
    repo = here.parents[2]
    roots = [repo]
    try:
        completed = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["git", "worktree", "list", "--porcelain"],  # noqa: S607
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        logger.debug("git worktree list failed (%s); using module root only", exc)
        return roots
    if completed.returncode != 0:
        return roots
    for block in completed.stdout.split("\n\n"):
        bare = False
        detached = False
        path: str | None = None
        for line in block.splitlines():
            stripped = line.strip()
            if stripped == "bare":
                bare = True
            elif stripped == "detached":
                detached = True
            elif stripped.startswith("worktree "):
                path = stripped[len("worktree "):].strip()
        if path is None or bare or detached:
            continue
        p = Path(path)
        if p.is_dir():
            roots.append(p)
    return roots


def default_wave_roots() -> list[Path]:
    """``data/bqes2`` dirs of every worktree that has one (deterministic order)."""
    seen: set[Path] = set()
    roots: list[Path] = []
    for wt in _git_worktree_roots():
        cand = wt / "data" / "bqes2"
        if cand.is_dir() and cand not in seen:
            seen.add(cand)
            roots.append(cand)
    return roots


def _index_candidate_files(wave_roots: list[Path]) -> tuple[dict[str, Path], dict[str, Path]]:
    """Map candidate_id (and grid-level id) → first wave candidate file.

    First match wins in ``wave_roots`` order so resolution is deterministic.
    """
    by_full: dict[str, Path] = {}
    by_grid: dict[str, Path] = {}
    for root in wave_roots:
        for path in sorted(root.rglob("candidates/*.json")):
            by_full.setdefault(path.stem, path)
            by_grid.setdefault(_grid_level_id(path.stem), path)
    return by_full, by_grid


def resolve_candidate_params(
    candidate_id: str,
    wave_roots: list[Path] | None = None,
    *,
    _index: tuple[dict[str, Path], dict[str, Path]] | None = None,
) -> tuple[dict[str, float | int], str]:
    """Resolve a retally candidate's param set from wave-run candidate files.

    Search order per candidate id:

    1. exact file stem match (the per-symbol form, e.g.
       ``dc-rsi-m5-eurusd-rnd2026111722-01.json``);
    2. grid-level id (symbol segment stripped, e.g. the shared grid manifest
       form ``kz-adx-m5-rnd20261107-47.json``).

    Returns ``(params, params_source)``.  Raises ``ValueError`` when no file
    resolves or the file carries no ``params`` mapping — a missing param set
    must never silently degrade to family defaults.
    """
    if _index is None:
        roots = wave_roots if wave_roots is not None else default_wave_roots()
        _index = _index_candidate_files(roots)
    by_full, by_grid = _index
    path = by_full.get(candidate_id) or by_grid.get(_grid_level_id(candidate_id))
    if path is None:
        raise ValueError(
            f"candidate '{candidate_id}': no wave candidate file resolved "
            f"(searched {len(by_full)} candidate files under "
            f"{len(set(p.parents[2] for p in by_full.values()))} data/bqes2 roots); "
            f"cannot run without its param set — refusing to default"
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    params = payload.get("params")
    if not isinstance(params, dict) or not params:
        raise ValueError(
            f"candidate '{candidate_id}': resolved file {path} has no usable "
            f"'params' mapping (got {type(params).__name__}) — refusing to default"
        )
    return dict(params), str(path)


# ── Ingestion ────────────────────────────────────────────────────────────────


def _normalize_entry(entry: dict, wave_roots: list[Path] | None, _index) -> CandidateSpec:
    """One retally/CLI entry → validated CandidateSpec (fail-loud)."""
    candidate_id = entry.get("candidate_id")
    if not candidate_id or not isinstance(candidate_id, str):
        raise ValueError(f"candidate entry missing 'candidate_id': {entry!r}")

    symbol = entry.get("symbol")
    if not symbol or not isinstance(symbol, str):
        raise ValueError(f"candidate '{candidate_id}': missing 'symbol'")
    timeframe = entry.get("timeframe") or entry.get("tf")
    if not timeframe or not isinstance(timeframe, str):
        raise ValueError(f"candidate '{candidate_id}': missing 'timeframe'/'tf'")

    strategy_class = entry.get("strategy_class")
    family = entry.get("family")
    if strategy_class is None:
        if family is None:
            raise ValueError(
                f"candidate '{candidate_id}': needs 'strategy_class' (card "
                f"format) or 'family' (retally format) — got neither"
            )
        strategy_class = FAMILY_TO_STRATEGY_CLASS.get(family)
        if strategy_class is None:
            raise ValueError(
                f"candidate '{candidate_id}': family '{family}' is not in "
                f"FAMILY_TO_STRATEGY_CLASS (known: {sorted(FAMILY_TO_STRATEGY_CLASS)})"
            )
    if strategy_class not in STRATEGY_CLASS_MAP:
        raise KeyError(
            f"candidate '{candidate_id}': strategy_class '{strategy_class}' is "
            f"not in STRATEGY_CLASS_MAP (known: {sorted(STRATEGY_CLASS_MAP)})"
        )

    extra = {
        k: entry[k]
        for k in ("wave", "mean_pf", "mean_sharpe", "tpy")
        if k in entry
    }

    params = entry.get("params")
    if params is not None:
        if not isinstance(params, dict) or not params:
            raise ValueError(
                f"candidate '{candidate_id}': inline 'params' must be a "
                f"non-empty mapping (got {params!r})"
            )
        return CandidateSpec(
            candidate_id=candidate_id,
            strategy_class=strategy_class,
            params=dict(params),
            symbol=symbol.upper(),
            timeframe=timeframe.upper(),
            family=family,
            params_source="inline",
            extra=extra,
        )
    resolved, source = resolve_candidate_params(
        str(candidate_id), wave_roots, _index=_index
    )
    return CandidateSpec(
        candidate_id=candidate_id,
        strategy_class=strategy_class,
        params=resolved,
        symbol=symbol.upper(),
        timeframe=timeframe.upper(),
        family=family,
        params_source=source,
        extra=extra,
    )


def load_candidates_file(
    path: str | Path,
    wave_roots: list[Path] | None = None,
) -> list[CandidateSpec]:
    """Load + normalize a candidates artifact (card or retally format).

    Accepts:

    * a JSON LIST of entries (card format and/or retally rows);
    * a JSON dict with ``combined_qualifiers_sorted_by_mean_pf_desc`` (the
      consolidated paper-gate retally artifact — the admitted qualifier list
      is used as-is).

    Returns specs in file order.  Raises on the FIRST invalid/unresolvable
    entry (fail-loud; no partial silent ingestion).
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"candidates file not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        entries = payload.get("combined_qualifiers_sorted_by_mean_pf_desc")
        if not isinstance(entries, list):
            raise ValueError(
                f"{path}: dict payload lacks "
                f"'combined_qualifiers_sorted_by_mean_pf_desc' list — "
                f"unrecognized candidates artifact"
            )
    elif isinstance(payload, list):
        entries = payload
    else:
        raise ValueError(
            f"{path}: expected a JSON list or the consolidated-retally dict, "
            f"got {type(payload).__name__}"
        )
    if not entries:
        raise ValueError(f"{path}: zero candidate entries — refusing empty run")

    roots = wave_roots if wave_roots is not None else default_wave_roots()
    _index = _index_candidate_files(roots)
    return [_normalize_entry(e, roots, _index) for e in entries]
