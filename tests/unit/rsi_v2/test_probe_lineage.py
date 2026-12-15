"""Lineage tests for probe_lineage (card 52594a38).

All fixtures live in tmp_path — the real probe trees are never touched.
Rule 31: pins and the cited-probe rule are tested on BOTH sides of the
threshold, and "never modifies a historical probe" is proven by sha256
before/after a full report run over a read-only fixture tree.
"""

from __future__ import annotations

import hashlib
import os
import stat

import pytest
from rsi_v2 import probe_lineage
from rsi_v2.probe_lineage import (
    CitedProbeRefusal,
    NoProbeTreeError,
    PinDriftError,
    build_report,
    check_cited_probes,
    check_pins,
    pin_probes,
)


def _make_tree(tmp_path):
    root = tmp_path / "repo"
    probe = root / "data" / "bqes2" / "fix-card"
    probe.mkdir(parents=True)
    (probe / "helper_probe.py").write_text(
        f"from rsi_v2.probe_sim import HELPER_MARKER\nM = '{probe_lineage.HELPER_MARKER}'\n",
        encoding="utf-8",
    )
    (probe / "legacy_probe.py").write_text(
        "delta = (lows[j] - entry) * direction\nexit_reason = 'sl'\n",
        encoding="utf-8",
    )
    (probe / "notes.txt").write_text("no markers here\n", encoding="utf-8")
    return root


def test_lineage_report_counts_and_pins(tmp_path):
    root = _make_tree(tmp_path)
    rep = build_report(root)
    assert rep["helper_marker_count"] == 1
    assert any(p.endswith("helper_probe.py") for p in rep["helper_marker_files"])
    assert rep["predicate_count"] == 1
    assert any(p.endswith("legacy_probe.py") for p in rep["predicate_files"])
    assert rep["pinned_probe_count"] == 2  # py-only pin scope (rework r2)
    assert all(rel.endswith(".py") for rel in rep["probe_sha256"])
    assert rep["pin_scope"] == "py"
    assert rep["scanned_root"] == str(root.resolve())
    for rel, digest in rep["probe_sha256"].items():
        assert digest == hashlib.sha256((root / rel).read_bytes()).hexdigest()


def test_pin_identical_no_raise_one_byte_raises(tmp_path):
    """Rule 31 both sides: identical raises nothing; one byte raises, named."""
    root = _make_tree(tmp_path)
    pinned = pin_probes(root)
    check_pins(pinned, root)  # unchanged: no raise

    victim = root / "data" / "bqes2" / "fix-card" / "legacy_probe.py"
    victim.write_text(
        "delta = (lows[j] - entry) * direction\nexit_reason = 'tp'\n",  # one changed byte
        encoding="utf-8",
    )
    with pytest.raises(PinDriftError) as ei:
        check_pins(pinned, root)
    assert "legacy_probe.py" in str(ei.value)


def test_cited_probe_marker_both_sides(tmp_path):
    """Marker-cited probe accepted; unmarked-cited probe refused, named."""
    root = _make_tree(tmp_path)
    marked = "data/bqes2/fix-card/helper_probe.py"
    unmarked = "data/bqes2/fix-card/legacy_probe.py"
    check_cited_probes(f"evidence from {marked} per artifact json", root)  # accepted

    with pytest.raises(CitedProbeRefusal) as ei:
        check_cited_probes(f"findings from {unmarked} (card x)", root)
    assert unmarked in str(ei.value)


def test_cited_probe_missing_file_refused(tmp_path):
    root = _make_tree(tmp_path)
    with pytest.raises(CitedProbeRefusal) as ei:
        check_cited_probes("cites data/bqes2/fix-card/ghost.py", root)
    assert "ghost.py" in str(ei.value)


def test_runs_probe_dirs_are_enumerated(tmp_path):
    """Regression (r2): runs/probe-* dirs are scanned (name-match, bare)."""
    root = tmp_path / "repo"
    runs = root / "runs" / "probe-demo"
    runs.mkdir(parents=True)
    (runs / "legacy.py").write_text(
        "delta = (lows[j] - entry) * direction\n", encoding="utf-8"
    )
    rep = build_report(root)
    assert rep["predicate_count"] == 1
    assert any(p.startswith("runs/probe-demo/") for p in rep["probe_sha256"])


def test_no_probe_tree_probe_dirs_but_no_py_raises(tmp_path):
    """Probe folders exist but hold no .py: NoProbeTreeError, root named."""
    root = tmp_path / "repo"
    probe = root / "runs" / "probe-empty"
    probe.mkdir(parents=True)
    (probe / "notes.txt").write_text("not a script\n", encoding="utf-8")
    for fn in (build_report, pin_probes):
        with pytest.raises(NoProbeTreeError) as ei:
            fn(root)
        assert str(root.resolve()) in str(ei.value)
    with pytest.raises(NoProbeTreeError):
        check_pins({}, root)


def test_no_probe_tree_no_probe_dir_raises(tmp_path):
    """No probe folder at all: NoProbeTreeError, root named."""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    for fn in (build_report, pin_probes):
        with pytest.raises(NoProbeTreeError) as ei:
            fn(root)
        assert str(root.resolve()) in str(ei.value)
    with pytest.raises(NoProbeTreeError):
        check_pins({}, root)


def test_linked_worktree_root_refused(tmp_path):
    """Rework r3: .git as a regular FILE (linked worktree) raises even with
    probe .py present; the message names the root."""
    root = _make_tree(tmp_path)
    (root / ".git").write_text("gitdir: /somewhere/else/.git/worktrees/x\n", encoding="utf-8")
    for fn in (build_report, pin_probes):
        with pytest.raises(NoProbeTreeError) as ei:
            fn(root)
        assert str(root.resolve()) in str(ei.value)
        assert "canonical checkout" in str(ei.value)
    with pytest.raises(NoProbeTreeError) as ei:
        check_pins({}, root)
    assert str(root.resolve()) in str(ei.value)


def test_git_directory_root_not_refused(tmp_path):
    """Rework r3: a root whose .git is a DIRECTORY (canonical checkout)
    still builds a report; no .git at all is not refused either."""
    root = _make_tree(tmp_path)
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert build_report(root)["pinned_probe_count"] == 2
    bare = tmp_path / "exported"
    (bare / "data" / "bqes2" / "fix-card").mkdir(parents=True)
    (bare / "data" / "bqes2" / "fix-card" / "legacy_probe.py").write_text(
        "delta = (lows[j] - entry) * direction\n", encoding="utf-8"
    )
    assert build_report(bare)["predicate_count"] == 1


def test_lineage_never_modifies_probes(tmp_path):
    """'Never modifies' is proven: read-only fixture tree, sha before == after."""
    root = _make_tree(tmp_path)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    for f in files:
        os.chmod(f, os.stat(f).st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    try:
        before = {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
        report = build_report(root)
        pins = pin_probes(root)
        check_pins(pins, root)
        marked = report["helper_marker_files"][0]
        check_cited_probes(f"spot-check artifact cites {marked}", root)
        after = {str(f): hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
        assert before == after
    finally:
        for f in files:
            os.chmod(f, os.stat(f).st_mode | stat.S_IWUSR)
