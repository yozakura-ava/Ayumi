"""Migration-tool tests for the v2 cycle-ledger quarantine migration
(card 91dfe6c0-dc7d-4e7c-b788-487d1012cf00, DELEG-REF).

Covers the card contract: dry-run writes nothing; --apply backs up
byte-for-byte BEFORE any mutation, quarantines every foreign row verbatim
into the archive behind a provenance header, rewrites the ledger to typed
pointer rows (+ retained valid rows byte-verbatim), and passes the RUNNER's
own strict reader (cycle_runner.read_ledger) with no ordinal minted;
refusals when backup/archive already exist; --verify detects tampering;
the b4-pilot-verdict NO-GO row (card 385e6261) stays queryable through its
pointer row.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import cycle_runner as CR  # noqa: E402
from rsi_v2 import ledger_migration as LM  # noqa: E402

LM_SCRIPT = Path(LM.__file__)
NOW = "2026-11-25T23:00:00Z"

# The REAL foreign rows (b4 row content shortened; keys identical).
FOREIGN_LINES = [
    '{"ts": "2026-11-24T00:41:00Z", "phase": "awaiting-b1", "note": "v2 substrate not landed"}',
    '{"ts": "2026-11-24T06:47:00Z", "phase": "awaiting-b1", "note": "v2 substrate not landed"}',
    '{"ts": "2026-11-24T12:41:00Z", "phase": "awaiting-b1", "note": "v2 substrate not landed"}',
    '{"ts":"2026-11-24T18:41Z","phase":"awaiting-b1","note":"v2 substrate not landed (probe: tables= bars, bars_legacy_v1)"}',
    '{"ts": "2026-11-25T00:16Z", "phase": "b4-pilot-verdict", "card": "'
    + LM.B4_QUERY_CARD
    + '", "verdict": "reject-with-reason (NO-GO on five-lens fan)", '
    '"gates_frozen_utc": "2026-11-25T00:06Z (before evaluation; no tuning)", '
    '"result_summary": "0/26 gate-eligible tests familywise-calibrated", '
    '"report": "/home/<user>/.openclaw/workspace/data/research/'
    '385e6261-5184-4208-90b3-3a7eff629200.md"}',
    '{"ts":"2026-11-25T06:41Z","phase":"runner-blocked","note":"cycle_runner FAIL exit=1: foreign-schema rows — refusing"}',
    '{"ts":"2026-11-25T18:41Z","phase":"runner-blocked","note":"cycle_runner FAIL exit=1: foreign-schema rows — refusing"}',
]

VALID_MARKER = {
    "schema": LM.RUNNER_SCHEMA,
    "kind": CR.KIND_BLOCKED,
    "reason": "anchor gate blocked (fixture valid row)",
    "cycle_number": None,
    "cycle_3": False,
    "manifest_ref": None,
    "manifest_sha256": None,
    "completed_at_utc": "2026-11-25T12:00:00Z",
}


def _write_ledger(tmp_path: Path, extra_valid: bool = False) -> Path:
    p = tmp_path / "data" / "rsi" / "v2-cycle-ledger.jsonl"
    p.parent.mkdir(parents=True)
    lines = list(FOREIGN_LINES)
    if extra_valid:
        lines.append(json.dumps(VALID_MARKER, sort_keys=True))
    p.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")
    return p


def _run_cli(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(LM_SCRIPT), *argv],  # noqa: S603 — fixed argv,
        # no shell; test-harness invocation of the repo tool under test.
        capture_output=True, text=True, timeout=60)


# ---------------------------------------------------------------------------
# constants agree with the runner (the strictness contract)
# ---------------------------------------------------------------------------
def test_constants_match_runner():
    assert LM.RUNNER_SCHEMA == CR.CYCLE_LEDGER_SCHEMA
    assert LM.ROW_CLOCK_FIELDS == CR.ROW_CLOCK_FIELDS
    assert LM.DELEG_REF == "91dfe6c0-dc7d-4e7c-b788-487d1012cf00"


def test_classify_contract():
    rec, reason = LM.classify_line(FOREIGN_LINES[0])
    assert reason and rec is not None and rec.get("schema") is None
    valid = json.dumps(VALID_MARKER, sort_keys=True)
    rec, reason = LM.classify_line(valid)
    assert reason is None and rec["kind"] == CR.KIND_BLOCKED
    rec, reason = LM.classify_line("{not json")
    assert reason and rec is None


# ---------------------------------------------------------------------------
# dry run: full plan, ZERO writes
# ---------------------------------------------------------------------------
def test_dry_run_writes_nothing(tmp_path, capsys):
    ledger = _write_ledger(tmp_path)
    before = ledger.read_bytes()
    rc = _run_cli("--ledger", str(ledger), "--now", NOW)
    assert rc.returncode == 0
    out = rc.stdout
    assert ledger.read_bytes() == before, "dry run mutated the ledger"
    d = ledger.parent
    assert not (d / "v2-cycle-ledger.pre-migration-backup.jsonl").exists()
    assert not (d / "v2-cycle-ledger.foreign-archive.jsonl").exists()
    assert "DRY RUN" in out
    assert "foreign: 7" in out
    for needle in ("b4-pilot-verdict", "runner-blocked", "awaiting-b1",
                   LM.B4_QUERY_CARD[:12]):
        assert needle in out
    capsys.readouterr()  # silence pytest capture warning


# ---------------------------------------------------------------------------
# apply: backup-first, verbatim quarantine, runner-valid ledger
# ---------------------------------------------------------------------------
def _apply(ledger: Path, extra: list[str] | None = None) -> subprocess.CompletedProcess:
    return _run_cli("--ledger", str(ledger), "--apply", "--now", NOW,
                    *(extra or []))


def test_apply_full_contract(tmp_path):
    ledger = _write_ledger(tmp_path)
    original_bytes = ledger.read_bytes()
    archive = ledger.parent / "v2-cycle-ledger.foreign-archive.jsonl"
    backup = ledger.parent / "v2-cycle-ledger.pre-migration-backup.jsonl"

    rc = _apply(ledger)
    assert rc.returncode == 0, rc.stderr
    assert '"verify": "PASS"' in rc.stdout

    # backup first, byte-for-byte, and retained
    assert backup.exists()
    assert backup.read_bytes() == original_bytes
    assert backup.with_suffix(".jsonl.sha256").exists() or \
        Path(str(backup) + ".sha256").exists()

    # archive: provenance header + every original line VERBATIM, in order
    a_lines = archive.read_text(encoding="utf-8").splitlines()
    header = json.loads(a_lines[0])
    assert header["schema"] == LM.ARCHIVE_SCHEMA
    assert header["deleg_ref"] == LM.DELEG_REF
    assert header["original_ledger_sha256"]
    assert header["quarantined_line_count"] == 7
    assert a_lines[1:] == FOREIGN_LINES, "archive is not byte-verbatim"

    # canonical ledger: the RUNNER's own strict reader accepts it now
    rows = CR.read_ledger(ledger)
    assert len(rows) == 7
    assert all(r["schema"] == CR.CYCLE_LEDGER_SCHEMA for r in rows)
    pointers = [r for r in rows if r["kind"] == LM.KIND_POINTER]
    assert len(pointers) == 7

    # pointer rows consume NO ordinal
    assert CR.cycle_rows(rows) == []
    assert CR.next_cycle_number(rows) == 1

    # per-row provenance: archive line + original sha match, byte-level
    import hashlib
    for i, p in enumerate(pointers):
        q = p["quarantine"]
        assert q["archive_line"] == i + 2  # archive line 1 is the header
        assert q["original_line"] == i + 1
        orig = a_lines[q["archive_line"] - 1]
        assert hashlib.sha256(orig.encode()).hexdigest() == q["original_sha256"]
        assert q["deleg_ref"] == LM.DELEG_REF
        assert q["migrated_at_utc"] == NOW

    # b4-pilot-verdict queryable through its pointer row
    b4 = [p for p in pointers if p["summary"].get("card") == LM.B4_QUERY_CARD]
    assert len(b4) == 1
    assert b4[0]["summary"]["verdict"].startswith("reject-with-reason (NO-GO")
    assert b4[0]["summary"]["report"].endswith("385e6261-5184-4208-90b3-3a7eff629200.md")
    assert LM.B4_QUERY_CARD in a_lines[b4[0]["quarantine"]["archive_line"] - 1]

    # pointer row ids are runner-canonical (same derivation as the runner)
    for p in pointers:
        assert p["row_id"] == CR.row_id(CR.canonical_row_body(p))

    # checksum sidecars on all three artifacts
    for f in (ledger, archive, backup):
        assert Path(str(f) + ".sha256").exists()


def test_apply_mixed_ledger_retains_valid_rows_verbatim(tmp_path):
    ledger = _write_ledger(tmp_path, extra_valid=True)
    rc = _apply(ledger)
    assert rc.returncode == 0, rc.stderr
    new_text = ledger.read_text(encoding="utf-8")
    valid_line = json.dumps(VALID_MARKER, sort_keys=True) + "\n"
    assert valid_line in new_text, "retained row not kept byte-verbatim"
    rows = CR.read_ledger(ledger)
    assert len(rows) == 8
    assert len([r for r in rows if r["kind"] == CR.KIND_BLOCKED]) == 1
    # plan said 7 foreign + 1 retained
    assert '"quarantined": 7' in rc.stdout


def test_apply_twice_refuses_backup_clobber(tmp_path):
    ledger = _write_ledger(tmp_path)
    assert _apply(ledger).returncode == 0
    rc = _apply(ledger)
    assert rc.returncode == 2
    assert "never overwrite a backup" in rc.stderr


def test_apply_refuses_existing_archive(tmp_path):
    ledger = _write_ledger(tmp_path)
    archive = ledger.parent / "v2-cycle-ledger.foreign-archive.jsonl"
    archive.write_text("pre-existing\n", encoding="utf-8")
    rc = _apply(ledger)
    assert rc.returncode == 2
    assert "never clobber an archive" in rc.stderr
    # the ledger was not touched by the refused run
    assert len(json.loads(ledger.read_text().splitlines()[0])) == 3


def test_apply_missing_ledger_refused(tmp_path):
    rc = _run_cli("--ledger", str(tmp_path / "nope.jsonl"), "--apply")
    assert rc.returncode == 2
    assert "missing" in rc.stderr


def test_apply_clean_ledger_is_noop(tmp_path):
    p = tmp_path / "clean.jsonl"
    p.write_text(json.dumps(VALID_MARKER, sort_keys=True) + "\n", encoding="utf-8")
    rc = _run_cli("--ledger", str(p), "--apply", "--now", NOW)
    assert rc.returncode == 0
    assert "nothing to migrate" in rc.stdout
    assert not (tmp_path / "clean.pre-migration-backup.jsonl").exists()


# ---------------------------------------------------------------------------
# verify mode
# ---------------------------------------------------------------------------
def test_verify_passes_and_detects_tampering(tmp_path):
    ledger = _write_ledger(tmp_path)
    archive = ledger.parent / "v2-cycle-ledger.foreign-archive.jsonl"
    assert _apply(ledger).returncode == 0
    rc = _run_cli("--ledger", str(ledger), "--verify")
    assert rc.returncode == 0
    assert "VERIFY PASS" in rc.stdout

    # tamper: append a foreign row to the migrated ledger
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": "X", "phase": "rogue"}\n')
    rc = _run_cli("--ledger", str(ledger), "--verify")
    assert rc.returncode == 1
    assert "foreign row schema" in rc.stderr

    # tamper: rewrite an archived row (information loss must be loud)
    saved = archive.read_bytes()
    lines = archive.read_text(encoding="utf-8").splitlines()
    lines[3] = '{"ts": "rewritten", "phase": "awaiting-b1"}'
    archive.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")
    Path(str(archive) + ".sha256").unlink()
    rc = _run_cli("--ledger", str(ledger), "--verify")
    assert rc.returncode == 1
    assert "sha256 mismatch" in rc.stderr
    archive.write_bytes(saved)  # restore for tmp hygiene


def test_real_ledger_shape_matches_fixture(tmp_path):
    """The fixture mirrors the REAL ledger: 7 rows, all foreign, b4 row at
    line 5, runner-blocked markers at 6-7 (guards against the fixture
    drifting from the live-data shape this tool was built for)."""
    ledger = _write_ledger(tmp_path)
    plan = LM.plan(ledger, "data/rsi/v2-cycle-ledger.foreign-archive.jsonl")
    assert plan["original_line_count"] == 7
    assert plan["foreign_count"] == 7
    assert plan["retained_count"] == 0
    b4 = plan["foreign_rows"][4]
    assert b4["record"]["card"] == LM.B4_QUERY_CARD
    assert b4["record"]["phase"] == "b4-pilot-verdict"
    assert b4["archive_line"] == 6
