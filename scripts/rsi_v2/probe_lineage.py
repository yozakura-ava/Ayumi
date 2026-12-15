"""Probe lineage report + cited-probe rule (card 52594a38).

Builds the ``probe_lineage`` report: files carrying the probe-sim helper
marker, files carrying the historical short-side predicate
``(lows[j] - entry) * direction``, other hand-rolled simulators, and one
sha256 per historical probe file under ``data/bqes2/*/`` and
``runs/probe-*/`` — the cycle's spot-check artifact.

Pin scope (rework r2, Finding 2): the pins and the three file lists cover
PROBE SCRIPTS ONLY — files whose name ends in ``.py``. Live run output
(``runs/probe-*`` churns every run) must never enter a pin or a drift check;
only the scripts are stable lineage surfaces.

Rules:
- Historical probes are read and pinned, NEVER edited (the report is
  returned/caller-written; this module never writes into the probe trees).
- Pin drift (any changed byte) raises :class:`PinDriftError` naming the file.
- The cited-probe rule: an artifact citing a probe file that does not carry
  the helper marker is refused (:class:`CitedProbeRefusal`, naming the file).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from rsi_v2.probe_sim import HELPER_MARKER, repo_root

#: The historical short-side predicate the probes carried.
SHORT_PREDICATE = "(lows[j] - entry) * direction"

#: Roots scanned for historical probes (relative to the repo root).
PROBE_ROOTS = ("data/bqes2", "runs")

_PROBE_DIR_RE = re.compile(r"^probe-")
_HEURISTIC_SIM_RE = re.compile(r"\bexit_reason\b")


class NoProbeTreeError(AssertionError):
    """The scanned root holds no probe script (.py) under any probe dir.

    An empty probe tree must never produce a report that looks clean.
    Also raised (rework r3): when the root is a linked git worktree. The
    untracked historical probe trees exist only in the canonical checkout;
    a worktree can carry tracked probe scripts, so a "clean-looking" or
    partial report from the wrong tree is reachable — the root is refused.
    """


def probe_dirs(root: Path | None = None) -> list[Path]:
    """Every historical probe directory, deterministically enumerated.

    ``data/bqes2/<any-dir>`` and ``runs/probe-*``. Read-only access only.
    """
    base = root if root is not None else repo_root()
    dirs: list[Path] = []
    for d in sorted((base / "data" / "bqes2").glob("*")):
        if d.is_dir():
            dirs.append(d)
    runs = base / "runs"
    if runs.is_dir():
        for d in sorted(runs.iterdir()):
            # d.name is bare ("probe-xxx"): the "runs/" prefix is the parent.
            if d.is_dir() and _PROBE_DIR_RE.match(d.name):
                dirs.append(d)
    return dirs


def _refuse_linked_worktree(base: Path) -> None:
    """Raise NoProbeTreeError when base is a linked git worktree (r3 guard).

    A linked worktree's ``.git`` is a regular FILE pointing at the main
    checkout's gitdir; the canonical checkout has a ``.git`` DIRECTORY. A
    root with no ``.git`` at all (test fixtures, an exported tree) is not
    refused.
    """
    git = base / ".git"
    if git.is_file():
        raise NoProbeTreeError(
            f"{base.resolve()} is a linked git worktree (.git is a file, "
            "not a directory). The untracked historical probe trees exist "
            "only in the canonical checkout; pass that checkout as root."
        )


def probe_files(root: Path | None = None) -> list[Path]:
    """Every file under every probe directory (sorted, deterministic)."""
    base = root if root is not None else repo_root()
    _refuse_linked_worktree(base)  # r3: before anything is read
    dirs = probe_dirs(base)
    if not dirs:
        raise NoProbeTreeError(
            f"no probe directory found under {base.resolve()}; "
            "an empty probe tree must never produce a report that looks clean"
        )
    files: list[Path] = []
    for d in dirs:
        files.extend(sorted(p for p in d.rglob("*.py") if p.is_file()))
    if not files:
        raise NoProbeTreeError(
            f"no probe script (.py) found under the probe directories of "
            f"{base.resolve()}; an empty probe tree must never produce a "
            "report that looks clean"
        )
    return files


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _scan_file(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return {
        "helper_marker": HELPER_MARKER in text,
        "short_predicate": SHORT_PREDICATE in text,
        "heuristic_sim": _HEURISTIC_SIM_RE.search(text) is not None,
    }


def build_report(root: Path | None = None) -> dict:
    """The probe_lineage report. Reads probes; writes nothing anywhere."""
    base = root if root is not None else repo_root()
    marker_files: list[str] = []
    predicate_files: list[str] = []
    other_sims: list[str] = []
    pins: dict[str, str] = {}
    for f in probe_files(base):
        rel = str(f.relative_to(base))
        flags = _scan_file(f)
        if flags["helper_marker"]:
            marker_files.append(rel)
        if flags["short_predicate"]:
            predicate_files.append(rel)
        if flags["heuristic_sim"] and not flags["helper_marker"]:
            other_sims.append(rel)
        pins[rel] = sha256_file(f)
    return {
        "schema": "ayumi-probe-lineage-v1",
        "scanned_root": str(base.resolve()),
        "pin_scope": "py",
        "helper_marker": HELPER_MARKER,
        "helper_marker_count": len(marker_files),
        "helper_marker_files": marker_files,
        "short_predicate": SHORT_PREDICATE,
        "predicate_count": len(predicate_files),
        "predicate_files": predicate_files,
        "other_hand_rolled_sims": other_sims,
        "pinned_probe_count": len(pins),
        "probe_sha256": pins,
    }


def pin_probes(root: Path | None = None) -> dict[str, str]:
    """Pin every historical probe script (.py) by sha256 (relpath -> digest).

    Pin scope is ``py`` (rework r2): live run output under ``runs/probe-*``
    is never pinned and never checked for drift.
    """
    base = root if root is not None else repo_root()
    return {str(f.relative_to(base)): sha256_file(f) for f in probe_files(base)}


class PinDriftError(AssertionError):
    """A pinned probe file changed by even one byte."""


def check_pins(pinned: dict[str, str], root: Path | None = None) -> None:
    """Re-derive every pin; raise :class:`PinDriftError` on any drift.

    THE GUARD: removing the comparison (making this a no-op) must turn the
    lineage suite red through the test that expects the raise.
    """
    base = root if root is not None else repo_root()
    current = pin_probes(base)
    for rel, digest in pinned.items():
        now = current.get(rel)
        if now is None:
            raise PinDriftError(f"pinned probe file is gone: {rel}")
        if now != digest:
            raise PinDriftError(f"probe drift detected (sha256 changed): {rel}")


class CitedProbeRefusal(AssertionError):
    """An artifact cites a probe file without the helper marker."""


def find_cited_probes(artifact_text: str) -> list[str]:
    """Probe-relative paths cited anywhere in an artifact's text."""
    cites: list[str] = []
    for m in re.finditer(r"(?:data/bqes2/|runs/probe-)[A-Za-z0-9_./-]+", artifact_text):
        cites.append(m.group(0))
    return cites


def check_cited_probes(artifact_text: str, root: Path | None = None) -> list[str]:
    """Refuse any cited probe file that does not carry the helper marker.

    THE GUARD: a probe cited by an artifact must be helper-stamped, else the
    artifact's numbers may come from a drifted hand-rolled simulator. Raises
    :class:`CitedProbeRefusal` naming the file. Returns the cited relpaths
    when all are helper-stamped.
    """
    base = root if root is not None else repo_root()
    cited = find_cited_probes(artifact_text)
    refused: list[str] = []
    for rel in cited:
        f = base / rel
        if not f.is_file():
            raise CitedProbeRefusal(f"cited probe file does not exist: {rel}")
        if not _scan_file(f)["helper_marker"]:
            refused.append(rel)
    if refused:
        raise CitedProbeRefusal(
            "cited probe(s) without the helper marker are refused: "
            + ", ".join(refused)
        )
    return cited


def write_report(report: dict, path) -> Path:
    """Write the report to the caller-named path only (never a probe tree)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return p


def main() -> int:  # pragma: no cover - CLI convenience
    print(json.dumps(build_report(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
