#!/usr/bin/env python3
"""RSI-V2 deploy-completeness guard (card 64c714be, incident 2026-11-24 20:05:20Z).

Static check that the ``rsi_v2`` import closure of
``scripts/rsi_v2/live_emission.py`` ships atomically from this repo to a
deployed engine tree. The 2026-11-24 incident shipped ``live_emission.py``
without ``artifacts.py``/``contract.py``/``__init__.py``; emitter init is
loud-not-fatal at runtime, so a partial deploy stayed silent until the first
live fill dropped a row. This guard is the loud boundary at DEPLOY time.

Modes:
    --repo            check this repo's own scripts/rsi_v2 package
                      (self-consistency; default mode).
    --target DIR      check a deployed tree: ``rsi_v2`` modules are resolved
                      from DIR/scripts/rsi_v2 (or DIR/rsi_v2), purely via
                      AST parsing. Target code is NEVER imported or executed.

The closure is computed dynamically: an AST walk starting at
``live_emission.py`` follows every ``import rsi_v2.*`` /
``from rsi_v2.* import ...`` statement transitively. A future added
``rsi_v2.*`` import is picked up without editing this guard.

Read-only and deterministic: no file is written or modified on either tree.

Usage:
    python3 scripts/check_rsi_v2_deploy_closure.py --repo
    python3 scripts/check_rsi_v2_deploy_closure.py --target /path/to/engine-tree

Exit codes: 0 = complete closure present; 1 = missing closure member(s);
2 = usage/argument error.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

ROOT_MODULE = "rsi_v2"
ENTRY = "live_emission"
PACKAGE_DIRNAME = ROOT_MODULE  # directory name of the package on a tree


def _rsi_v2_imports(tree: ast.AST) -> set[str]:
    """Return rsi_v2.* module names imported anywhere in one parsed module."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == ROOT_MODULE or alias.name.startswith(ROOT_MODULE + "."):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            # ``from rsi_v2.x import y`` and ``from rsi_v2 import x`` both
            # introduce rsi_v2.x (or rsi_v2 itself) into the import graph.
            if mod == ROOT_MODULE:
                found.add(ROOT_MODULE)
            elif mod.startswith(ROOT_MODULE + "."):
                found.add(mod)
    return found


def compute_closure(package_dir: Path) -> tuple[set[str], dict[str, Path]]:
    """Static AST import closure of live_emission over rsi_v2.* modules.

    Returns (closure, module->file map). Never executes parsed code.
    """
    entry_file = package_dir / f"{ENTRY}.py"
    if not entry_file.is_file():
        raise FileNotFoundError(f"entry module not found: {entry_file}")
    closure: set[str] = set()
    resolved: dict[str, Path] = {}
    queue = [f"{ROOT_MODULE}.{ENTRY}"]
    visited: set[str] = set()
    while queue:
        modname = queue.pop()
        if modname in visited:
            continue
        visited.add(modname)
        if modname == ROOT_MODULE:
            queue.append(f"{ROOT_MODULE}.__init__")
            visited.add(modname)
            continue
        parts = modname.split(".")
        rel = parts[1:]
        if rel == ["__init__"]:
            path = package_dir / "__init__.py"
        else:
            candidate = package_dir.joinpath(*rel)
            py = candidate.with_suffix(".py")
            path = py if py.is_file() else candidate / "__init__.py"
        if not path.is_file():
            # The caller reports missing modules from (closure - present);
            # keep walking what we can.
            closure.add(modname)
            continue
        resolved[modname] = path
        closure.add(modname)
        parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for imported in sorted(_rsi_v2_imports(parsed)):
            if imported == ROOT_MODULE:
                queue.append(f"{ROOT_MODULE}.__init__")
                continue
            queue.append(imported)
    return closure, resolved


def check_tree(package_dir: Path, label: str) -> tuple[int, list[str]]:
    """Check a scripts/rsi_v2 package dir; return (exit_code, problem lines)."""
    if not package_dir.is_dir():
        return 2, [f"ERROR: {label}: package dir not found: {package_dir}"]
    try:
        closure, resolved = compute_closure(package_dir)
    except FileNotFoundError as exc:
        return 2, [f"ERROR: {label}: {exc}"]
    missing = sorted(m for m in closure if m not in resolved)
    if missing:
        lines = [f"PARTIAL DEPLOY detected in {label} ({package_dir}):"]
        for mod in missing:
            rel = mod.replace(ROOT_MODULE + ".", "", 1) if mod != ROOT_MODULE else "__init__"
            lines.append(f"  MISSING: module '{mod}' expected at {package_dir / rel}.py")
        lines.append(
            f"closure size {len(closure)}; {len(missing)} missing — deploy is incomplete."
        )
        return 1, lines
    members = sorted(resolved)
    print(
        f"OK: {label} ({package_dir}): rsi_v2 import closure of "
        f"{ROOT_MODULE}.{ENTRY} complete — {len(members)} modules: "
        + ", ".join(members)
    )
    return 0, []


def _package_dir_for_target(target: Path) -> Path | None:
    """Resolve the rsi_v2 package dir on a deployed tree without importing it."""
    for cand in (target / "scripts" / PACKAGE_DIRNAME, target / PACKAGE_DIRNAME):
        if (cand / f"{ENTRY}.py").is_file() or cand.is_dir():
            return cand
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Static deploy-completeness guard for the rsi_v2 import "
        "closure of scripts/rsi_v2/live_emission.py (read-only; never "
        "executes checked code)."
    )
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--repo", action="store_true", help="check this repo's scripts/rsi_v2")
    group.add_argument("--target", metavar="DIR", help="check a deployed tree directory")
    args = ap.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    if args.repo:
        return check_tree(script_dir / ROOT_MODULE, "repo")[0]
    target = Path(args.target).resolve()
    pkg = _package_dir_for_target(target)
    if pkg is None:
        print(
            f"ERROR: {target}: no '{PACKAGE_DIRNAME}/{ENTRY}.py' found under "
            "scripts/ or the tree root",
            file=sys.stderr,
        )
        return 2
    code, lines = check_tree(pkg, f"target {target}")
    for line in lines:
        print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
