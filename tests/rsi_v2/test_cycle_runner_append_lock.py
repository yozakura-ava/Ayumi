#!/usr/bin/env python3
"""Runner-level append lock for the cycle ledger (card f5a3f80d, DELEG-REF).

Pins the BQES checklist assertions:
  * concurrent_append_no_silent_loss — two threads appending distinct rows
    to one ledger both land; ordinals/rows preserved, no silent loss;
  * loser_fails_loud_or_blocks — under contention the second writer
    serializes via the lock (or raises); never returns success with a
    lost row;
  * single_writer_unchanged — serial append_row keeps the pre-change
    contract (newline patch, atomic rewrite, checksum sidecar consistent);
  * fresh_and_no_trailing_newline_ledgers — both existing-byte edge cases
    produce a valid newline-terminated ledger under the lock;
  * lock_failure_fails_loud — a missing lock primitive raises
    LedgerLockUnavailable, never an unlocked append.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402


def _assert_sidecar_matches(ledger: Path) -> None:
    """Sidecar (written under the lock) matches the on-disk ledger bytes."""
    sidecar = Path(str(ledger) + ".sha256")
    assert sidecar.exists()
    assert sidecar.read_text().split()[0] == A.sha256_file(ledger)


def _row(n: int) -> dict:
    """Minimal valid cycle-ledger row body (distinct per writer)."""
    return {"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
            "cycle_number": n, "note": f"row-{n}"}


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- concurrent_append_no_silent_loss -------------------------------------

def test_concurrent_append_no_silent_loss(tmp_path: Path) -> None:
    """Two threads, one ledger: BOTH rows land, nothing silently lost."""
    ledger = tmp_path / "ledger.jsonl"
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def writer(n: int) -> None:
        try:
            barrier.wait()  # maximize overlap
            CR.append_row(ledger, _row(n))
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"writers raised: {errors}"

    rows = _read_lines(ledger)
    numbers = sorted(r["cycle_number"] for r in rows)
    assert numbers == [1, 2], f"silent row loss: ledger holds {numbers}"
    # checksum sidecar written under the same lock — consistent with file
    _assert_sidecar_matches(ledger)


# --- loser_fails_loud_or_blocks --------------------------------------------

def test_loser_fails_loud_or_blocks(tmp_path: Path) -> None:
    """Contention never returns success with a lost row: serialize-or-raise."""
    ledger = tmp_path / "ledger.jsonl"
    CR.append_row(ledger, _row(1))

    acquired = threading.Event()
    done = threading.Event()

    def contended() -> None:
        with CR.ledger_append_lock(ledger):
            acquired.set()  # only after the outer holder released
        done.set()

    with CR.ledger_append_lock(ledger):  # outer holder
        t = threading.Thread(target=contended)
        t.start()
        t.join(timeout=2)
        assert not acquired.is_set(), "lock did not serialize contention"
    # the holder released; the contended writer must now acquire (serialized,
    # not lost) or raise — never return success with a lost row.
    assert done.wait(timeout=10), "contended lock acquisition deadlocked"
    # after release, append still works
    CR.append_row(ledger, _row(2))
    assert sorted(r["cycle_number"] for r in _read_lines(ledger)) == [1, 2]


def test_lock_failure_fails_loud(tmp_path: Path, monkeypatch) -> None:
    """Missing lock primitive → loud error, file untouched, no append."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(b"")
    monkeypatch.setattr(CR, "fcntl", None)
    with pytest.raises(CR.LedgerLockUnavailable):
        CR.append_row(ledger, _row(1))
    assert ledger.read_bytes() == b"", "unlocked append happened despite lock failure"


# --- single_writer_unchanged -----------------------------------------------

def test_single_writer_unchanged(tmp_path: Path) -> None:
    """Serial append: newline patch + atomic rewrite + sidecar, byte-exact."""
    ledger = tmp_path / "ledger.jsonl"
    sha1 = CR.append_row(ledger, _row(1))
    sha2 = CR.append_row(ledger, _row(2))
    assert sha1 != sha2  # sidecar tracks content
    lines = ledger.read_bytes().splitlines()
    assert len(lines) == 2
    assert all(json.loads(line)["cycle_number"] == n
               for line, n in zip(lines, (1, 2)))
    assert ledger.read_bytes().endswith(b"\n")
    _assert_sidecar_matches(ledger)
    # deterministic re-append of identical body is just appended again
    before = ledger.read_bytes()
    CR.append_row(ledger, _row(2))
    assert ledger.read_bytes() == before + before.splitlines()[-1] + b"\n"


# --- fresh_and_no_trailing_newline_ledgers ---------------------------------

def test_fresh_ledger(tmp_path: Path) -> None:
    """Fresh ledger (no bytes) → one valid newline-terminated row."""
    ledger = tmp_path / "ledger.jsonl"
    CR.append_row(ledger, _row(7))
    raw = ledger.read_bytes()
    assert raw.endswith(b"\n")
    assert json.loads(raw.decode("utf-8"))["cycle_number"] == 7
    _assert_sidecar_matches(ledger)


def test_no_trailing_newline_ledger(tmp_path: Path) -> None:
    """Ledger missing its trailing newline → patched correctly under lock."""
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_bytes(json.dumps(_row(1), sort_keys=True).encode("utf-8"))
    CR.append_row(ledger, _row(2))
    raw = ledger.read_bytes()
    assert raw.endswith(b"\n")
    rows = _read_lines(ledger)
    assert [r["cycle_number"] for r in rows] == [1, 2], \
        "newline patch corrupted the existing row"
    _assert_sidecar_matches(ledger)
