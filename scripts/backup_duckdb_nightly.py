#!/home/ava-agent/projects/Ayumi/.venv/bin/python
"""Nightly DuckDB backup for the Ayumi engine live surface (card db43689f).

BACKUP METHOD (documented per checklist edge case 1): option (b) —
**snapshot-with-WAL file copy, then checkpoint-replay into the artifact.**

Why not option (a) (ATTACH-based checkpoint export): DuckDB permits only one
process to hold a read-write connection to a database file. The live engine
keeps /home/ava-agent/projects/Ayumi/data/ayumi_market.duckdb open read-write
with an ACTIVE .wal (verified 2026-11-15 23:45Z and 2026-11-16 00:00Z, agent
owned), so a second process cannot ATTACH the live file at all — method (a)
is unavailable without stopping the engine, which is forbidden (engine under
soak until 2026-11-16 22:35Z AGENT-OWNED; this job NEVER stops, restarts,
signals, or opens the engine's file through DuckDB).

Method (b) works while the writer runs:
  1. crash-consistent snapshot: copy the .duckdb and its .wal TOGETHER, then
     re-stat the live files; if either changed during the copy, the whole
     snapshot is discarded and retried (torn-snapshot guard);
  2. checkpoint-replay: open the scratch copy with DuckDB (WAL replay),
     CHECKPOINT it, verify the `bars` table is readable and non-empty,
     close — producing a single self-contained artifact file;
  3. atomic install: os.replace() onto the final artifact name (same
     filesystem), then sha256 + size are printed for the audit trail.

Other guarantees:
  - fail-loud size guard (TimescaleDB backup script pattern): missing,
    zero-byte, truncated, or undersized-vs-baseline artifacts are rejected
    with a non-zero exit. Baseline = live DB size measured at run time
    (15,216,640 bytes at build time); floor = max(10 MiB, 0.75 x live size),
    i.e. ~11.4 MiB today.
  - retention: keep-daily 14 — the newest artifact of each of the last 14
    calendar days survives, everything else is pruned. (Prior-art note: the
    PG16 backup script from card 577f1e35 was not locatable on disk — rg
    over the repo and agent workspaces found no pg_dump/retention script and
    the workboard id does not resolve — so the checklist fallback
    keep-daily 14 is used; it matches the sibling openclaw-backup tarball
    job spec (--keep-daily 14) in sprint reina-2026-11-15-004.)
  - alerting: a consecutive-failure counter is persisted NEXT TO the
    artifacts (.consecutive_failures). The 2nd consecutive failure writes
    an alert file into data/ops/ (ALERT-duckdb-nightly-backup-<utc>.md) and
    the process exits non-zero, so the automation status flips to error.
  - cron/systemd-safe: absolute paths everywhere, interpreter pinned in the
    shebang, PATH normalized defensively at startup. Production service
    rules per card db43689f: runs unfenced (NO cpu_guard) by design.

Usage:
    backup_duckdb_nightly.py                          # full nightly run
    backup_duckdb_nightly.py --verify-artifact PATH   # guard-only check
    backup_duckdb_nightly.py --retention-only         # prune only
Directory/flag overrides exist for tests and drills; production defaults
are the absolute constants below.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# --- Production constants (absolute; cron environments inherit nothing) ----

PYTHON = "/home/ava-agent/projects/Ayumi/.venv/bin/python"
LIVE_DB = Path("/home/ava-agent/projects/Ayumi/data/ayumi_market.duckdb")
LIVE_WAL = Path(str(LIVE_DB) + ".wal")
BACKUP_DIR = Path("/home/ava-agent/projects/Ayumi/data/ops/backups/ayumi-duckdb")
OPS_DIR = Path("/home/ava-agent/projects/Ayumi/data/ops")

KEEP_DAILY = 14                 # retention window (see docstring prior-art note)
MIN_BYTES_ABS = 10 * 1024 * 1024  # 10 MiB absolute floor
FLOOR_FRACTION = 0.75           # ...or 75% of live size, whichever is larger
SNAPSHOT_ATTEMPTS = 4           # torn-snapshot retries before failing
ARTIFACT_RE = re.compile(r"^ayumi_market-(\d{8})-(\d{6})\.duckdb$")

CRON_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class BackupError(RuntimeError):
    """A fail-loud backup/guard failure."""


def assert_no_placeholder_paths() -> None:
    """Fail loud if a sanitized checkout (placeholder paths) is deployed.

    Card 6de132d8: origin/main carried <user> placeholder constants, so the
    nightly run failed with a misleading 'live database is missing' error.
    This guard makes that deployment state fail with an actionable message
    instead (DELEG-REF: 6de132d8).
    """
    for _name, _val in (("PYTHON", PYTHON), ("LIVE_DB", str(LIVE_DB)),
                        ("LIVE_WAL", str(LIVE_WAL)), ("BACKUP_DIR", str(BACKUP_DIR)),
                        ("OPS_DIR", str(OPS_DIR))):
        if "<user>" in _val:
            raise BackupError(
                "placeholder-paths detected — sanitized checkout deployed; "
                "restore real-path script "
                "(see data/bug-diagnoses/6de132d8-a2ec-4b48-9c0d-b15d3721d0bf.md)"
            )


class TornSnapshot(BackupError):
    """Live files changed while the snapshot was being copied."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _artifact_name(ts: datetime) -> str:
    return f"ayumi_market-{ts.strftime('%Y%m%d')}-{ts.strftime('%H%M%S')}.duckdb"


def min_bytes_for(live_db: Path) -> int:
    """Guard floor with headroom: max(absolute floor, FLOOR_FRACTION x live)."""
    try:
        live_size = live_db.stat().st_size
    except FileNotFoundError as exc:
        raise BackupError(f"live database is missing: {live_db}") from exc
    if live_size <= 0:
        raise BackupError(f"live database is missing or zero-byte: {live_db}")
    return max(MIN_BYTES_ABS, int(live_size * FLOOR_FRACTION))


def snapshot_files(live_db: Path, live_wal: Path, scratch: Path) -> None:
    """Copy db+wal together into scratch; reject if the live files moved.

    The live database is NEVER opened through DuckDB here — this is a plain
    filesystem copy, so the engine's write lock is untouched.
    """
    s1_db = live_db.stat()
    s1_wal = live_wal.stat() if live_wal.exists() else None
    shutil.copy2(live_db, scratch / live_db.name)
    if s1_wal is not None:
        shutil.copy2(live_wal, scratch / live_wal.name)
    s2_db = live_db.stat()
    s2_wal = live_wal.stat() if live_wal.exists() else None
    if (s1_db.st_size, s1_db.st_mtime_ns) != (s2_db.st_size, s2_db.st_mtime_ns):
        raise TornSnapshot("live .duckdb changed during snapshot copy")
    if s1_wal is not None and s2_wal is not None:
        if (s1_wal.st_size, s1_wal.st_mtime_ns) != (
            s2_wal.st_size,
            s2_wal.st_mtime_ns,
        ):
            raise TornSnapshot("live .wal changed during snapshot copy")
    if s1_wal is not None and s2_wal is None:
        raise TornSnapshot("live .wal removed during snapshot copy (writer checkpointed)")


def checkpoint_replay(scratch_db: Path) -> int:
    """Open the copy (replays its WAL), CHECKPOINT, verify `bars`, close.

    Returns the verified bar row count. Raises BackupError on any tear or
    emptiness so the caller can retry or fail loudly.
    """
    import duckdb  # venv interpreter is pinned in the shebang

    try:
        con = duckdb.connect(str(scratch_db))  # WAL replay happens on open
        try:
            row = con.execute("SELECT COUNT(*) FROM bars").fetchone()
            bars = int(row[0]) if row else 0
            if bars <= 0:
                raise BackupError(f"replayed copy has an empty bars table: {scratch_db}")
            con.execute("CHECKPOINT")  # fold WAL into the single artifact file
        finally:
            con.close()
    except BackupError:
        raise
    except Exception as exc:  # torn copy / corrupt WAL surface here
        raise BackupError(f"checkpoint-replay failed for {scratch_db}: {exc}") from exc
    wal_left = Path(str(scratch_db) + ".wal")
    if wal_left.exists() and wal_left.stat().st_size > 0:
        raise BackupError(f"WAL not folded into artifact after CHECKPOINT: {wal_left}")
    return bars


def run_guard(artifact: Path, min_bytes: int) -> dict:
    """Fail-loud size guard: missing / zero-byte / truncated / undersized."""
    if not artifact.exists():
        raise BackupError(f"guard: artifact missing: {artifact}")
    size = artifact.stat().st_size
    if size == 0:
        raise BackupError(f"guard: artifact is zero-byte: {artifact}")
    if size < min_bytes:
        raise BackupError(
            f"guard: artifact undersized/truncated: {artifact} "
            f"({size} bytes < floor {min_bytes})"
        )
    return {"path": str(artifact), "bytes": size, "min_bytes": min_bytes}


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_counter(backup_dir: Path) -> int:
    cf = backup_dir / ".consecutive_failures"
    try:
        return int(cf.read_text().strip() or "0")
    except (OSError, ValueError):
        return 0


def write_counter(backup_dir: Path, value: int) -> Path:
    cf = backup_dir / ".consecutive_failures"
    cf.parent.mkdir(parents=True, exist_ok=True)
    cf.write_text(f"{value}\n")
    return cf


def write_alert(ops_dir: Path, *, reason: str, backup_dir: Path, live_db: Path,
                consecutive: int) -> Path:
    """Write the data/ops/ alert file (checklist edge case 5)."""
    now = _utcnow()
    alert = ops_dir / f"ALERT-duckdb-nightly-backup-{now.strftime('%Y%m%dT%H%M%SZ')}.md"
    ops_dir.mkdir(parents=True, exist_ok=True)
    alert.write_text(
        "# ALERT: ayumi DuckDB nightly backup failing\n\n"
        f"- card: db43689f-1566-46f8-9723-66b8e08fe1de\n"
        f"- utc: {now.isoformat()}\n"
        f"- consecutive_failures: {consecutive}\n"
        f"- last_error: {reason}\n"
        f"- backup_dir: {backup_dir}\n"
        f"- live_db: {live_db}\n"
        "- action: inspect backup script stdout under the systemd unit "
        "(journalctl --user -u ayumi-duckdb-backup.service); the engine was "
        "not touched by this job.\n"
    )
    return alert


def record_failure(backup_dir: Path, ops_dir: Path, reason: str,
                   live_db: Path) -> dict:
    """Increment the persisted counter; alert on the 2nd consecutive failure."""
    n = read_counter(backup_dir) + 1
    write_counter(backup_dir, n)
    out = {"consecutive_failures": n}
    if n >= 2:
        alert = write_alert(ops_dir, reason=reason, backup_dir=backup_dir,
                            live_db=live_db, consecutive=n)
        out["alert"] = str(alert)
        print(f"ALERT WRITTEN path={alert} consecutive_failures={n}")
    return out


def record_success(backup_dir: Path) -> None:
    write_counter(backup_dir, 0)


def prune_backups(backup_dir: Path, keep_daily: int = KEEP_DAILY) -> dict:
    """keep-daily N: newest artifact per calendar day for the last N days."""
    by_day: dict[str, list[Path]] = {}
    for p in backup_dir.iterdir():
        m = ARTIFACT_RE.match(p.name)
        if m and p.is_file():
            by_day.setdefault(m.group(1), []).append(p)
    days = sorted(by_day, reverse=True)[:keep_daily]
    keep: set[Path] = set()
    for day in days:
        keep.add(max(by_day[day], key=lambda p: p.name))  # newest HHMMSS of the day
    deleted: list[str] = []
    for paths in by_day.values():
        for p in sorted(paths, key=lambda q: q.name):
            if p not in keep:
                p.unlink()
                deleted.append(str(p))
    print(f"PRUNE keep_daily={keep_daily} kept={len(keep)} deleted={len(deleted)}")
    for d in deleted:
        print(f"PRUNE deleted={d}")
    return {"kept": len(keep), "deleted": deleted}


def run_backup(*, live_db: Path = LIVE_DB, live_wal: Path = LIVE_WAL,
               backup_dir: Path = BACKUP_DIR, ops_dir: Path = OPS_DIR,
               min_bytes: int | None = None) -> Path:
    """Full backup: snapshot -> replay -> guard -> atomic install.

    Raises BackupError (after recording the failure) if all attempts fail.
    Returns the installed artifact path on success.
    """
    if min_bytes is None:
        min_bytes = min_bytes_for(live_db)
    backup_dir.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for attempt in range(1, SNAPSHOT_ATTEMPTS + 1):
        scratch = Path(tempfile.mkdtemp(prefix=".staging-", dir=backup_dir))
        try:
            snapshot_files(live_db, live_wal, scratch)
            scratch_db = scratch / live_db.name
            bars = checkpoint_replay(scratch_db)
            run_guard(scratch_db, min_bytes)  # fail-loud before install
            artifact = backup_dir / _artifact_name(_utcnow())
            os.replace(scratch_db, artifact)
            shutil.rmtree(scratch, ignore_errors=True)
            record_success(backup_dir)
            print(
                f"BACKUP OK artifact={artifact} bytes={artifact.stat().st_size} "
                f"sha256={sha256_of(artifact)} bars={bars} "
                f"min_bytes={min_bytes} attempts={attempt}"
            )
            return artifact
        except (TornSnapshot, BackupError) as exc:
            last_error = exc
            print(f"BACKUP RETRY attempt={attempt} error={exc}")
            shutil.rmtree(scratch, ignore_errors=True)
            continue
        finally:
            shutil.rmtree(scratch, ignore_errors=True) if scratch.exists() else None
    reason = f"all {SNAPSHOT_ATTEMPTS} snapshot attempts failed; last error: {last_error}"
    print(f"BACKUP FAIL error={reason}")
    info = record_failure(backup_dir, ops_dir, reason, live_db)
    raise BackupError(reason + f" consecutive_failures={info['consecutive_failures']}")


def verify_artifact(path: Path, *, backup_dir: Path = BACKUP_DIR,
                    ops_dir: Path = OPS_DIR, live_db: Path = LIVE_DB,
                    min_bytes: int | None = None) -> dict:
    """Guard-only check (drills + cron self-checks); counter-aware."""
    if min_bytes is None:
        min_bytes = min_bytes_for(live_db)
    try:
        info = run_guard(path, min_bytes)
    except BackupError as exc:
        print(f"GUARD FAIL artifact={path} min_bytes={min_bytes} reason={exc}")
        res = record_failure(backup_dir, ops_dir, str(exc), live_db)
        raise BackupError(f"{exc} (consecutive_failures={res['consecutive_failures']})") from exc
    print(f"GUARD PASS artifact={info['path']} bytes={info['bytes']} min_bytes={min_bytes}")
    record_success(backup_dir)
    return info


def main(argv: list[str] | None = None) -> int:
    assert_no_placeholder_paths()  # card 6de132d8: fail loud BEFORE any backup work
    os.environ["PATH"] = CRON_PATH  # defensive: cron environments inherit nothing
    ap = argparse.ArgumentParser(description="Nightly DuckDB backup (card db43689f)")
    ap.add_argument("--verify-artifact", metavar="PATH", default=None,
                    help="guard-only check of an existing artifact")
    ap.add_argument("--retention-only", action="store_true", help="prune only")
    ap.add_argument("--backup-dir", type=Path, default=BACKUP_DIR)
    ap.add_argument("--ops-dir", type=Path, default=OPS_DIR)
    ap.add_argument("--live-db", type=Path, default=LIVE_DB)
    ap.add_argument("--keep-daily", type=int, default=KEEP_DAILY)
    ap.add_argument("--min-bytes", type=int, default=None,
                    help="override guard floor (tests/drills only)")
    args = ap.parse_args(argv)

    live_wal = Path(str(args.live_db) + ".wal")
    try:
        if args.verify_artifact:
            verify_artifact(Path(args.verify_artifact), backup_dir=args.backup_dir,
                            ops_dir=args.ops_dir, live_db=args.live_db,
                            min_bytes=args.min_bytes)
        elif args.retention_only:
            prune_backups(args.backup_dir, keep_daily=args.keep_daily)
        else:
            artifact = run_backup(live_db=args.live_db, live_wal=live_wal,
                                  backup_dir=args.backup_dir, ops_dir=args.ops_dir,
                                  min_bytes=args.min_bytes)
            prune_backups(args.backup_dir, keep_daily=args.keep_daily)
            print(f"DONE artifact={artifact}")
        return 0
    except BackupError as exc:
        print(f"EXIT NON-ZERO: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
