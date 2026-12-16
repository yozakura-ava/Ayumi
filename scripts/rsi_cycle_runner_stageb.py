#!/usr/bin/env python3
"""RSI Stage-B cycle runner — cycle 002, confluence era (proposals-only, level (a)).

Card: 4864096b-2c8a-4d1f-81f9-46b203be33f6.
Spec: docs/specs/ayumi-rsi-v1-stage-b-draft.md (rev 2) + ratified bar
docs/specs/ayumi-rsi-cabal-bar-ratified-2026-11-10.md.

Adapts cycle-001's harness reuse (scripts/rsi_cycle_runner.py) to Stage B:
  1. multi-factor confluence proposals — the wave-5 confluence families
     (killzone+ADX, Donchian+RSI, squeeze+MFI); constituents whose IS-window
     factor series correlate > 0.7 do NOT count as independent sources;
  2. each proposal carries: exact parameter diff, IS/OOS windows + bar counts,
     full metric vector, IS-derived EXPECTED-MOVE distribution (MFE in R),
     R:R check vs the Owner-owned floor 1.5 (version-hash anchored), and an
     IS->OOS calibration check on the expected-move distribution (K9);
  3. ranked by OOS expectancy NET of the Liora FTMO cost table
     (tournament.harness.cost_model_for);
  4. verdicts vs the ratified bar (dExp >= +0.10R, >= 30 OOS trades, dPF >= 0):
     'pass/bar-met' or 'block/bar-unmet<reason>';
  5. inert-parameter guard (K7.3): a diff whose (signals, orders, fills,
     exits) tuple is identical to its baseline is a LOUD cycle FAIL finding;
  6. emits data/rsi/cycle-002-review.json.

Execution (card ddc7e36f): the bar source moved to DUCKDB-DIRECT snapshots
of the live engine database.  The ayumi-rsi-runner image's bundled duckdb
cannot read the live DB file (storage v999 > 68 supported; recorded E6
evidence), so runs execute under the engine venv interpreter
(the repo's own .venv interpreter, duckdb 2.0.0).  Uses the
F3 cached indicator path (tournament.strategy_indicator_cache.
install_strategy_indicator_cache) for the confluence families; strategy
sources stay byte-identical.

Usage:
    python3 scripts/rsi_cycle_runner_stageb.py --cycle-id rsi-stage-b-cycle-NNN \
        --out data/rsi/cycle-NNN-review.json [--max-bars 8000] [--smoke]
    (--bars-source csv is fallback-only and requires --csv-justification)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(REPO_ROOT / "src"), str(REPO_ROOT / "src" / "forex_bot"),
           str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Card 1b852817 Part A: per-trade JSONL emission beside the review JSON.
from rsi_v2 import per_trade_emission as PTE  # noqa: E402

# Card 88900271: the aa278334 full-window experiment override finally gets a
# PRODUCTION caller -- this runner is the experiment harness.
from forex_bot import data_admission  # noqa: E402

SYMBOL = "XAUUSD"
#: Default per-cell bar cap when neither --max-bars nor --full-window is given.
#: Byte-identical to the pre-card default (--max-bars 8000).
DEFAULT_MAX_BARS = 8000
# AC4 (card ddc7e36f, ANOMALY-2 stale-metadata class): CYCLE_ID is
# parameterized so review JSONs self-identify truthfully.  Precedence:
# --cycle-id CLI > RSI_CYCLE_ID env > legacy default (kept identical to the
# last hardcoded value; every real cycle sets it explicitly).
CYCLE_ID_DEFAULT = "rsi-stage-b-cycle-003"
RISK_PER_TRADE = 0.005
RR_FLOOR = 1.5  # Owner-owned config (K7); the loop NEVER tunes it

# Card def77262 (owner rule 2026-12-13): the loop's DEFAULT target moves
# from TP1 = 1R to RR_FLOOR behind this switch. The flip is card
# 438e44cd (owner rule 2026-12-13T19:54:28Z; Craig-approved sprint
# 2026-12-15; card f573b7e9), landed together with the authorized second
# anchor re-record taken under the SAME commit — the manifest and the
# switch must agree. No env var, config file or CLI flag: a module-level
# boolean read by both runners.
TARGET_FLOOR_ON = True

#: Name of the stop rule in force (strategies_v2: sl_pips =
#: clamp(1.5 * ATR14, 10, 30) pips). Reported verbatim in loop_geometry.
STOP_RULE_NAME = "clamp(1.5 * ATR14, 10, 30) pips"


def loop_target(entry: float, stop: float, direction: int, tp_r: float) -> float:
    """THE loop exit-geometry site (card def77262, owner rule 2026-12-13).

    target = entry + direction * tp_r * abs(entry - stop). The target is
    ATTACHED TO THE STOP (risk-scaled) and the stop is never rewritten by
    this code path. Both run_cell and run_cell_v2 rescale through this one
    helper; the formula lives nowhere else.
    """
    return entry + direction * tp_r * abs(entry - stop)


def apply_loop_target(diff: dict, signals: list, closes: list) -> tuple[list, dict]:
    """Apply the proposal/default loop target to ``signals`` (card def77262).

    ONE shared implementation for run_cell and run_cell_v2. A proposal diff
    naming ``tp1_r`` below RR_FLOOR is REFUSED with an error naming both the
    offending value and the floor — refused BEFORE scoring, never scored
    lower, never clamped up; the gate is active in BOTH switch states.
    Default target: RR_FLOOR with TARGET_FLOOR_ON True (the active
    default since the card-438e44cd flip; re-recorded anchors assume it),
    1R pass-through with it False.

    Returns (signals, loop_geometry) where loop_geometry carries the ACTIVE
    geometry: stop_rule, tp_r, floor_met (computed from the active target,
    never hardcoded).
    """
    tp1_r = diff.get("tp1_r")
    if tp1_r is not None:
        tp_r = float(tp1_r)
        if tp_r < RR_FLOOR:
            raise ValueError(
                f"tp1_r {tp1_r} is below the owner floor {RR_FLOOR} "
                f"(R:R must stay at least {RR_FLOOR} x the stop distance)")
    elif not TARGET_FLOOR_ON:
        # DEFAULT GEOMETRY UNCHANGED (TP1 = 1R as emitted by walk_signals):
        # pass the signals through untouched so the OFF replay is
        # bit-identical to the base commit (AC3).
        return signals, {"stop_rule": STOP_RULE_NAME, "tp_r": 1.0,
                         "floor_met": False}
    else:
        tp_r = RR_FLOOR
    _closes = closes
    _rescaled = []
    for _bar_idx, _sl, _tp, _dir in signals:
        _entry = _closes[_bar_idx]
        _rescaled.append((_bar_idx, _sl,
                          loop_target(_entry, float(_sl), _dir, tp_r), _dir))
    signals = _rescaled
    return signals, {"stop_rule": STOP_RULE_NAME, "tp_r": tp_r,
                     "floor_met": tp_r >= RR_FLOOR}
RR_FLOOR_SOURCE_FILE = "docs/specs/ayumi-rsi-v1-stage-b-draft.md"
RR_FLOOR_SOURCE_SECTION = "S5.3"
RR_FLOOR_SOURCE = (f"{RR_FLOOR_SOURCE_FILE} {RR_FLOOR_SOURCE_SECTION} "
                   "(repo-tracked copy of the Owner-owned R:R floor, K7)")
CALIB_TOL_R = 0.5  # K9 calibration: |OOS mean true-MFE - IS mean true-MFE| tolerance, R
CALIB_MIN_N = 30  # K9: below this n the calibration check is OMITTED (not failed)
CORR_LIMIT = 0.7  # constituents correlated above this are ONE factor, not two
def _env_date(name: str, default: str) -> str:
    """Window boundary override (spec rev 3 section 10.1, card 8a35e3d9).

    Boundaries come from the environment (RSI_IS_START/RSI_IS_END/
    RSI_OOS_START/RSI_OOS_END, YYYY-MM-DD) so the holdout start moves
    without code edits; unset values fall back to the spec defaults.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    datetime.strptime(raw, "%Y-%m-%d")  # validate; raises on bad format
    return raw


# Spec rev 3 (docs/specs/ayumi-rsi-v1-stage-b-draft.md section 10.1):
# the 2026-04-01..2026-10-27 OOS is RETIRED (burnt; history-only). New
# holdout starts 2026-10-28 (>= 1 week purge/embargo after IS end) and
# runs to the last complete bar: the default OOS end is the day before
# the run date (UTC), advanced automatically at each cycle close;
# RSI_OOS_END pins it for reproducible/baseline re-runs.
_OOS_END_DEFAULT = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
WINDOWS = {
    "IS": (_env_date("RSI_IS_START", "2024-09-06"), _env_date("RSI_IS_END", "2026-03-31")),
    "OOS": (_env_date("RSI_OOS_START", "2026-10-28"), _env_date("RSI_OOS_END", _OOS_END_DEFAULT)),
}

#: How the expected-move distribution in this artifact is computed (K9).
MFE_DEFINITION = (
    "TRUE maximum favourable excursion in R units: per trade, the most "
    "favourable price reached over the trade's life (bar highs for longs, bar "
    "lows for shorts, from the bar AFTER the entry bar's close up to and "
    "including the exit bar) minus the entry price, divided by the risk "
    "distance |entry - stop_loss| (1R). It is NOT the realised/clipped P&L."
)


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    """Write `text` to `path` ATOMICALLY (card 27bd5fcc).

    Root-cause fix for the torn read that card 36dfebd0 only retried
    around: `Path.write_text()` truncates then writes IN PLACE, so a
    concurrent reader (the anchor-regression / recorded-input path, or a
    parallel cycle) can observe a truncated or half-written JSON document
    mid-write.

    This writes to a temp file in the SAME directory (same filesystem, so
    os.replace() is atomic), fsyncs the file, then os.replace()s it onto the
    target path.  A reader therefore only ever sees the complete previous
    document or the complete new one -- never a partial one.

    Fail-loud: any I/O error propagates unchanged; the temp file is removed
    on failure so no partial artifact is left behind, and the target file is
    left untouched.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _rr_floor_anchor() -> dict[str, Any]:
    """Anchor the Owner-owned R:R floor to its SOURCE LINE in the repo spec.

    The floor's version hash must change whenever the floor's source text
    changes, so that threshold-fitting against an unannounced floor change is
    detectable (Stage B S5.3 / K7).  Hashing the float ``1.5`` does NOT do
    that -- it is constant for any floor value written the same way, and it
    anchors nothing to the governing spec.  The spec itself is copied into
    the repo (docs/specs/) so the anchor survives outside the operator
    workspace.
    """
    path = REPO_ROOT / RR_FLOOR_SOURCE_FILE
    if not path.exists():
        raise FileNotFoundError(f"R:R floor source spec is missing from the repo: {path}")
    raw = path.read_bytes()
    lines = raw.decode("utf-8").splitlines()
    hits = [(i, ln) for i, ln in enumerate(lines, 1) if "R:R floor" in ln and "1.5" in ln]
    if not hits:
        raise ValueError(f"no R:R floor line (mentioning 1.5) found in {RR_FLOOR_SOURCE_FILE}")
    # Prefer the NORMATIVE line inside S5 ("floor starts at 1.5"); the header
    # bullet also mentions "R:R floor 1.5 start" and is not the rule itself.
    normative = [(i, ln) for i, ln in hits if "floor starts at" in ln]
    if normative:
        line_no, line = normative[0]
    else:
        s5_at = next((i for i, ln in enumerate(lines, 1) if ln.startswith("## 6.")), 0)
        after_s5 = [h for h in hits if h[0] > s5_at]
        line_no, line = (after_s5 or hits)[0]
    source_line = line.strip()
    return {
        "value": RR_FLOOR,
        "owner": "Owner (K7) — the loop may PROPOSE changes, only Owner sets them",
        "source_file": RR_FLOOR_SOURCE_FILE,
        "source_section": RR_FLOOR_SOURCE_SECTION,
        "source_line_number": line_no,
        "source_line": source_line,
        "source_file_sha256": hashlib.sha256(raw).hexdigest(),
        "version_hash": _sha256_text(source_line),
        "version_hash_basis": ("sha256 of the floor's SOURCE LINE text in the repo-tracked "
                               "governing spec (not the float value)"),
        "anchor_file": "data/rsi/cycle-002-review.json#rr_floor",
    }


# -- market data (card ddc7e36f: duckdb-direct snapshot source) --------------
#
# Owner decision (Owner 2026-11-17T00:22Z, folded on-card): the runner's
# hardcoded deep-CSV path was pre-ADR legacy; BOTH CSV sources are stale and
# the live DuckDB engine surface (ADR 01f96f57 DuckDB-permanent) is the only
# complete+freshest source.  The git-tracked deep CSV below remains ONLY as
# the frozen pre-DuckDB history (probed 2026-11-17T04:11Z: DuckDB XAUUSD M15
# starts 2026-06-29 23:30, so the IS window exists solely in the CSV) and as
# an explicit, justified fallback.  CSV refresh is NOT done (card note 4).
#
# The live writer holds an exclusive lock on the live database, so the runner
# NEVER opens the live file through DuckDB (and never touches the engine
# process).  Per cycle it snapshots instead: plain filesystem copy of the
# .duckdb AND .wal together, torn-snapshot guard (re-stat both live files;
# discard and retry), WAL replay + CHECKPOINT on the copy, then sha256-pin
# the checkpointed snapshot -- the exact bytes every query reads -- into the
# review JSON (data_source.snapshot).  That preserves the frozen-experiment
# property the git-tracked CSV used to provide.
#
# Window dispatch vs the DuckDB horizon:
#   window end   <= horizon  -> frozen CSV only (IS; byte-identical to the
#                               prior cycles' loads, so recorded cycle-003/004
#                               regression anchors stay comparable)
#   window start >= horizon  -> duckdb snapshot only (holdout/OOS)
#   spanning window          -> composite merge with the CSV-tail/DuckDB-head
#                               overlap verified bar-for-bar (fail-loud).
#
# E6-style admission checks (card note 2; convention ported from
# scripts/rsi_e6_data_admission.py + rsi_e6_gap_truncation_audit.py) run
# against the actually-loaded rows: gap histogram under the weekend/
# maintenance closure model, expected-vs-observed slot counts, tail
# freshness (<=48h AC2 gate), and gap_ledger rows read from the snapshot --
# the known Nov-13 hole (card 8a13ef0c drain pending) is CITED, never
# papered over.

SNAPSHOT_ATTEMPTS = 4
FRESHNESS_MAX_AGE_H = 48.0      # AC2 freshness gate (max bar age at run time)
AUDIT_STEP_MIN = 15             # M15 slot model for the admission audit
STEP = timedelta(minutes=AUDIT_STEP_MIN)
WINTER_MONTHS = {1, 2, 3, 11, 12}  # US-EST months (E6 closure model)


class SnapshotError(RuntimeError):
    """Fail-loud snapshot/checkpoint/consistency failure."""


class TornSnapshot(SnapshotError):
    """Live files kept changing while the snapshot was being copied."""


def _resolve_cycle_id(cli_value: str | None) -> tuple[str, str]:
    """AC4: cycle identity precedence --cycle-id > RSI_CYCLE_ID env > default."""
    if cli_value and cli_value.strip():
        return cli_value.strip(), "cli"
    env = os.environ.get("RSI_CYCLE_ID", "").strip()
    if env:
        return env, "env"
    return CYCLE_ID_DEFAULT, "default"


def _slot_in_weekend(ts: datetime) -> bool:
    """E6 weekend closure model: Friday close -> Sunday reopen (UTC).

    Winter (US-EST months): Friday stops after 20:45 (slots from 21:00 are
    closed), Sunday reopens 23:00.  Summer (US-DST months): Friday stops
    after 21:45 (slots from 22:00), Sunday reopens 22:00.  Saturday is
    entirely inside the closure.  Friday carries a 1-hour DST slack (hour >=
    close-1 counts as weekend): the venue shifts its close by exactly 1h at
    the US-DST transition weekends, which the month-keyed model straddles.
    """
    fri_close = 21 if ts.month in WINTER_MONTHS else 22
    sun_open = 23 if ts.month in WINTER_MONTHS else 22
    if ts.weekday() == 5:
        return True
    if ts.weekday() == 4:
        return ts.hour >= fri_close - 1  # 1h DST-transition slack
    if ts.weekday() == 6:
        return ts.hour < sun_open
    return False


def _slot_in_maintenance(ts: datetime) -> bool:
    """Daily venue maintenance, Mon-Thu: 21:00-21:59 UTC (US-DST months) or
    21:00-22:59 UTC (US-EST months).  Friday's late slots fold into the
    weekend model."""
    if ts.weekday() >= 4:  # Fri/Sat/Sun handled by the weekend model
        return False
    if ts.hour == 21:
        return True
    return ts.hour == 22 and ts.month in WINTER_MONTHS


def _resolve_live_db(repo_root: Path | None = None) -> Path:
    """Resolve the live market DuckDB without a hard-coded host path.

    Resolution order (card 9ba42092, mirrors _resolve_live_db() in
    scripts/rsi_v2/cycle_runner.py):
      1. AYUMI_MARKET_DB, when the env var is set;
      2. the repo-local data/ayumi_market.duckdb, resolved relative to
         THIS FILE's repo root (never the cwd, so the resolution is
         independent of where the runner is invoked from);
      3. otherwise a SnapshotError naming every path that was tried.

    Deterministic and pure: no wall-clock, no network, no cwd lookup.
    """
    root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    candidates: list[tuple[str, Path]] = []
    env_db = os.environ.get("AYUMI_MARKET_DB")
    if env_db:
        candidates.append(("AYUMI_MARKET_DB", Path(env_db)))
    candidates.append(("repo-local", root / "data" / "ayumi_market.duckdb"))
    tried: list[str] = []
    for label, path in candidates:
        tried.append(f"{label}={path}")
        if path.exists():
            return path
    raise SnapshotError(
        "live database is missing; tried: " + "; ".join(tried))


def snapshot_market_db(live_db=None, snapshot_dir=None, attempts=SNAPSHOT_ATTEMPTS,
                       copy_fn=None) -> dict:
    """Snapshot the live DuckDB: db+wal copied TOGETHER, torn-guard, then WAL
    replay + CHECKPOINT on the copy; sha256-pin the final artifact.

    Mirrors scripts/backup_duckdb_nightly.py method (b).  The live database
    is NEVER opened through DuckDB here and the engine process is never
    touched: this is a plain filesystem copy.
    """
    import duckdb  # noqa: PLC0415 -- venv interpreter (image duckdb < storage v999)

    if live_db is None:
        live_db = _resolve_live_db()
    else:
        live_db = Path(live_db)
    live_wal = Path(str(live_db) + ".wal")
    copy_fn = copy_fn or shutil.copy2
    if not live_db.exists():
        raise SnapshotError(f"live database is missing: {live_db}")
    if snapshot_dir is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snapshot_dir = Path(tempfile.gettempdir()) / f"ayumi_rsi_snapshot_{stamp}_{os.getpid()}"
    snapshot_dir = Path(snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snap_db = snapshot_dir / live_db.name

    torn = None
    attempt_used = 0
    for attempt in range(1, attempts + 1):
        attempt_used = attempt
        # L1 (card 4bdde205 item 6): discard any previous attempt's WAL copy
        # before re-copying. A torn retry where the live WAL vanished
        # (wal_gone) would otherwise leave the stale copy sitting in the
        # snapshot dir and replay it against the fresh db copy.
        snap_wal = snapshot_dir / live_wal.name
        if snap_wal.exists():
            snap_wal.unlink()
        s1_db = live_db.stat()
        s1_wal = live_wal.stat() if live_wal.exists() else None
        copy_fn(live_db, snap_db)
        if s1_wal is not None:
            copy_fn(live_wal, snapshot_dir / live_wal.name)
        s2_db = live_db.stat()
        s2_wal = live_wal.stat() if live_wal.exists() else None
        db_moved = (s1_db.st_size, s1_db.st_mtime_ns) != (s2_db.st_size, s2_db.st_mtime_ns)
        wal_moved = (s1_wal is not None and s2_wal is not None and
                     (s1_wal.st_size, s1_wal.st_mtime_ns) !=
                     (s2_wal.st_size, s2_wal.st_mtime_ns))
        wal_gone = s1_wal is not None and s2_wal is None
        if not (db_moved or wal_moved or wal_gone):
            torn = None
            break
        torn = {"attempt": attempt, "live_db_changed_during_copy": db_moved,
                "live_wal_changed_during_copy": wal_moved,
                "live_wal_removed_during_copy": wal_gone}
        time.sleep(0.5)
    if torn is not None:
        raise TornSnapshot(
            f"live files kept changing across {attempts} snapshot attempts: {torn}")

    try:
        con = duckdb.connect(str(snap_db))  # WAL replay happens on open
        try:
            row = con.execute("SELECT COUNT(*) FROM bars").fetchone()
            total = int(row[0]) if row else 0
            if total <= 0:
                raise SnapshotError(f"replayed snapshot has an empty bars table: {snap_db}")
            con.execute("CHECKPOINT")  # fold the copied WAL into the single file
        finally:
            con.close()
    except SnapshotError:
        raise
    except Exception as exc:  # torn copy / corrupt WAL surface here
        raise SnapshotError(f"checkpoint-replay failed for {snap_db}: {exc}") from exc
    wal_left = Path(str(snap_db) + ".wal")
    if wal_left.exists() and wal_left.stat().st_size > 0:
        raise SnapshotError(f"WAL not folded into snapshot after CHECKPOINT: {wal_left}")
    return {
        "snapshot_path": str(snap_db),
        "snapshot_sha256": hashlib.sha256(snap_db.read_bytes()).hexdigest(),
        "snapshot_bytes": snap_db.stat().st_size,
        "wal_present_at_copy": live_wal.exists(),
        "live_db_path": str(live_db),
        "live_db_bytes_at_copy": live_db.stat().st_size,
        "snapshot_taken_at": datetime.now(timezone.utc).isoformat(),
        "torn_snapshot_guard": {"attempts_used": attempt_used, "torn": torn is not None},
        "checkpointed": True,
        "note": ("plain-copy snapshot of db+wal, torn-guarded, WAL-replayed and "
                 "CHECKPOINTed; every bar query below reads THIS file read-only; "
                 "the sha256 pins the exact bytes used (frozen-experiment property)"),
    }


class MarketBars:
    """Per-cycle bar source: duckdb-direct snapshot primary; the frozen
    git-tracked deep CSV for pre-DuckDB history; CSV as fallback only with an
    explicit justification (card ddc7e36f note 4)."""

    def __init__(self, symbol: str = SYMBOL, source: str = "duckdb-snapshot",
                 live_db=None, snapshot_dir=None, csv_root=None,
                 csv_justification: str = ""):
        self.symbol = symbol
        self.source = source
        self.csv_justification = csv_justification or ""
        self.csv_root = (Path(csv_root) if csv_root
                         else REPO_ROOT / "data" / "exports" / "market_bars_deep")
        self.csv_path_used: str | None = None
        self.csv_sha256: str | None = None
        self.seam_check: dict | None = None
        self.provenance: dict | None = None
        self._con = None
        self._horizons: dict[str, tuple[int, int, int] | None] = {}
        if source == "csv":
            if not self.csv_justification.strip():
                raise SnapshotError(
                    "CSV source is fallback-only (card ddc7e36f note 4): pass a "
                    "non-empty --csv-justification documenting why duckdb-snapshot "
                    "is unusable for this run")
            return
        import duckdb  # noqa: PLC0415
        self.provenance = snapshot_market_db(live_db=live_db, snapshot_dir=snapshot_dir)
        self._con = duckdb.connect(self.provenance["snapshot_path"], read_only=True)

    # -- probes ----------------------------------------------------------
    def horizon_for(self, timeframe: str) -> tuple[int, int, int] | None:
        """(min_ts, max_ts, bar_count) for symbol/timeframe in the snapshot."""
        if timeframe not in self._horizons:
            row = None
            if self._con is not None:
                row = self._con.execute(
                    "SELECT MIN(timestamp_utc), MAX(timestamp_utc), COUNT(*) FROM bars "
                    "WHERE symbol = ? AND timeframe = ?",
                    [self.symbol, timeframe]).fetchone()
            self._horizons[timeframe] = (
                (int(row[0]), int(row[1]), int(row[2]))
                if row and row[2] else None)
        return self._horizons[timeframe]

    def gap_ledger_rows(self, timeframe: str, lo_ts: int, hi_ts: int) -> list[dict]:
        """gap_ledger entries overlapping [lo_ts, hi_ts) -- sequence-aware
        citation input; pending/partial rows are the card's known holes."""
        if self._con is None:
            return []
        out = []
        for gs, ge, reason, status in self._con.execute(
                "SELECT to_timestamp(gap_start_ts), to_timestamp(gap_end_ts), reason, status "
                "FROM gap_ledger WHERE symbol = ? AND timeframe = ? "
                "AND gap_end_ts >= ? AND gap_start_ts < ? ORDER BY gap_start_ts",
                [self.symbol, timeframe, int(lo_ts), int(hi_ts)]).fetchall():
            out.append({"gap_start_utc": gs.isoformat(), "gap_end_utc": ge.isoformat(),
                        "reason": reason, "status": status})
        return out

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def _ensure_con(self):
        """Lazy re-connect (ee2932e2): the runner's determinism pass re-runs
        cells after run_replay has closed the market source, so _read_duckdb
        used to hit AttributeError on NoneType.execute. Re-open the SAME
        sha-pinned snapshot file read-only — snapshot bytes never change, so
        a re-established connection is byte-equivalent to the original."""
        if self._con is None and self.provenance is not None:
            import duckdb  # noqa: PLC0415
            self._con = duckdb.connect(self.provenance["snapshot_path"],
                                       read_only=True)
        return self._con

    # -- readers ---------------------------------------------------------
    def _csv_path(self, timeframe: str):
        return self.csv_root / f"{self.symbol}_{timeframe}_full.csv"

    def _read_csv(self, timeframe: str, lo: datetime, hi: datetime) -> list:
        from backtest.types import Bar  # noqa: PLC0415

        path = self._csv_path(timeframe)
        if not path.exists():
            raise SnapshotError(f"frozen deep CSV is missing: {path}")
        if self.csv_sha256 is None:
            self.csv_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            self.csv_path_used = str(path)
        rows: list[Bar] = []
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                ts = datetime.strptime(row["Date"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc)
                if ts < lo or ts >= hi:
                    continue
                rows.append(Bar(time=ts, open=float(row["Open"]), high=float(row["High"]),
                                low=float(row["Low"]), close=float(row["Close"]),
                                volume=float(row["Volume"]), spread_pips=0.8))
        return rows

    def _read_duckdb(self, timeframe: str, lo: datetime, hi: datetime) -> list:
        from backtest.types import Bar  # noqa: PLC0415

        con = self._ensure_con()
        if con is None:
            raise SnapshotError(
                "duckdb source has no connection and no snapshot provenance "
                "to re-open (was it constructed with source='csv'?)")
        out: list[Bar] = []
        for ts, o, h, l, c, v in con.execute(
                "SELECT timestamp_utc, open, high, low, close, volume FROM bars "
                "WHERE symbol = ? AND timeframe = ? AND timestamp_utc >= ? "
                "AND timestamp_utc < ? ORDER BY timestamp_utc",
                [self.symbol, timeframe, int(lo.timestamp()), int(hi.timestamp())]
        ).fetchall():
            out.append(Bar(time=datetime.fromtimestamp(int(ts), tz=timezone.utc),
                           open=float(o), high=float(h), low=float(l), close=float(c),
                           volume=float(v or 0.0), spread_pips=0.8))
        return out

    def _verify_seam(self, csv_rows: list, duck_rows: list) -> dict:
        """CSV-tail/DuckDB-head overlap must agree bar-for-bar (fail-loud)."""
        csv_by_ts = {int(b.time.timestamp()): b for b in csv_rows}
        duck_by_ts = {int(b.time.timestamp()): b for b in duck_rows}
        overlap = sorted(set(csv_by_ts) & set(duck_by_ts))
        mismatches = []
        for t in overlap:
            a, b = csv_by_ts[t], duck_by_ts[t]
            fields = (("open", a.open, b.open), ("high", a.high, b.high),
                      ("low", a.low, b.low), ("close", a.close, b.close),
                      ("volume", a.volume, b.volume))
            bad = [n for n, x, y in fields if round(float(x), 9) != round(float(y), 9)]
            if bad:
                mismatches.append({
                    "ts_utc": datetime.fromtimestamp(t, tz=timezone.utc).isoformat(),
                    "fields": bad,
                    "csv_values": {n: getattr(a, n) for n in bad},
                    "duckdb_values": {n: getattr(b, n) for n in bad}})
        return {
            "csv_tail_utc": (datetime.fromtimestamp(max(csv_by_ts), tz=timezone.utc).isoformat()
                             if csv_by_ts else None),
            "duckdb_head_utc": (datetime.fromtimestamp(min(duck_by_ts), tz=timezone.utc).isoformat()
                                if duck_by_ts else None),
            "overlap_bars_checked": len(overlap),
            "mismatch_count": len(mismatches),
            "first_mismatches": mismatches[:5],
            "verified": len(mismatches) == 0 and len(overlap) > 0,
            "note": ("overlap is the frozen CSV's bars inside the duckdb-covered "
                     "region; a zero-overlap spanning seam raises fail-loud in "
                     "load_window (card 4bdde205 item 5) — it can no longer be "
                     "disclosed-and-passed"),
        }

    @staticmethod
    def _apply_cap(rows: list, cap: int | None):
        available = len(rows)
        truncated = cap is not None and available > cap
        if truncated:
            rows = rows[-cap:]  # keep the most recent (holdout end) bars
        meta = {"bars_available_in_window": available, "bars_used": len(rows),
                "bar_cap": cap, "bars_truncated": truncated}
        return rows, meta

    # -- main entry (same contract as the legacy load_bars) ---------------
    def load_window(self, timeframe: str, start: str, end: str, cap: int | None):
        lo = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hi = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        lo_ts, hi_ts = int(lo.timestamp()), int(hi.timestamp())
        if self.source == "csv":
            rows = self._read_csv(timeframe, lo, hi)
            if not rows:
                raise ValueError(f"no {self.symbol} {timeframe} bars in {start}..{end} "
                                 "(csv fallback)")
            rows, cm = self._apply_cap(rows, cap)
            meta = {"window_start": start, "window_end": end,
                    "source_mode": "csv-fallback",
                    "source_note": ("explicit fallback (card ddc7e36f note 4): "
                                    + self.csv_justification.strip()),
                    **cm}
            return rows, meta

        horizon = self.horizon_for(timeframe)
        if horizon is None:
            # DuckDB holds NO bars for this symbol/timeframe: frozen CSV with a
            # LOUD disclosure (never a silent source swap).
            rows = self._read_csv(timeframe, lo, hi)
            if not rows:
                raise ValueError(f"no {self.symbol} {timeframe} bars in {start}..{end}")
            rows, cm = self._apply_cap(rows, cap)
            meta = {"window_start": start, "window_end": end,
                    "source_mode": "frozen-csv",
                    "source_note": ("duckdb snapshot holds no bars for this "
                                    "symbol/timeframe; frozen CSV used and disclosed"),
                    **cm}
            return rows, meta

        db_min, db_max, db_total = horizon
        horizon_meta = {"duckdb_horizon_utc": (datetime.fromtimestamp(db_min, tz=timezone.utc)
                                               .isoformat() + ".." +
                                               datetime.fromtimestamp(db_max, tz=timezone.utc)
                                               .isoformat()),
                        "duckdb_bars_total": db_total}
        seam = None
        if hi_ts <= db_min:      # entirely pre-horizon -> frozen CSV
            rows = self._read_csv(timeframe, lo, hi)
            mode = "frozen-csv"
            note = ("window ends at/below the duckdb horizon; frozen git-tracked CSV "
                    "(unchanged, sha-pinned in data_source.frozen_csv)")
        elif lo_ts >= db_min:    # entirely inside duckdb coverage
            rows = self._read_duckdb(timeframe, lo, hi)
            mode = "duckdb-snapshot"
            note = ("window inside duckdb coverage; snapshot sha256 recorded in "
                    "data_source.snapshot")
        else:                    # spanning -> composite merge, seam verified
            duck_rows = self._read_duckdb(
                timeframe, datetime.fromtimestamp(db_min, tz=timezone.utc), hi)
            # Seam verification reads the CSV's bars INSIDE the duckdb-covered
            # region (the loaded halves themselves split at the horizon, so
            # they never overlap by construction).
            csv_overlap = self._read_csv(
                timeframe, datetime.fromtimestamp(db_min, tz=timezone.utc), hi)
            seam = self._verify_seam(csv_overlap, duck_rows)
            self.seam_check = seam
            if seam["mismatch_count"] > 0:
                raise SnapshotError(
                    f"seam verification FAILED: {seam['mismatch_count']} overlap bar(s) "
                    f"differ between frozen CSV and duckdb snapshot: "
                    f"{seam['first_mismatches']}")
            if seam["overlap_bars_checked"] == 0:
                raise SnapshotError(
                    "seam verification FAILED: zero-overlap spanning seam — no CSV "
                    "bar lands inside the duckdb-covered region to cross-verify "
                    "(rin M1 on ddc7e36f: disclosed-not-raised retired)")
            csv_rows = self._read_csv(
                timeframe, lo, datetime.fromtimestamp(db_min, tz=timezone.utc))
            rows = sorted(csv_rows + duck_rows, key=lambda b: b.time)
            mode = "composite"
            note = ("spanning window: frozen CSV prefix + duckdb snapshot suffix, "
                    "seam overlap verified bar-for-bar")
        self.seam_check = self.seam_check or seam
        if not rows:
            raise ValueError(f"no {self.symbol} {timeframe} bars in {start}..{end}")
        rows, cm = self._apply_cap(rows, cap)
        meta = {"window_start": start, "window_end": end,
                "source_mode": mode, "source_note": note,
                "seam_check": seam, **horizon_meta, **cm}
        return rows, meta


#: Set by main(); every load_bars() call dispatches to this source.
_MARKET_SOURCE: MarketBars | None = None


def _build_full_window_admission_connection(market: MarketBars,
                                            symbol: str = SYMBOL,
                                            timeframe: str = "M15"):
    """DuckDB connection exposing a ``market_bars`` view over the union of the
    frozen CSV history and the duckdb snapshot bars this run walks.

    WHY A DEDICATED CONNECTION (card 88900271): the admission surface
    (:mod:`forex_bot.data_admission`) is written against the TimescaleDB
    ``market_bars`` relation, while the RSI harness walks a duckdb SNAPSHOT
    of the market DB (table ``bars``) plus the frozen git-tracked CSV that
    carries the pre-duckdb history.  The snapshot alone holds only the
    recent slice of the history (verified live: XAUUSD/M15 in the snapshot
    spans ~4.4 months), so a snapshot-only depth would ALWAYS fail the
    retained ``MIN_WINDOW_MONTHS`` time floor even under
    ``full_window=True`` -- i.e. ``--full-window`` could never run.  The
    admission surface therefore measures the depth of the data the run
    ACTUALLY walks: the union of the CSV history and the snapshot bars,
    deduped on bar timestamp.

    The view keeps the canonical relation name and column surface
    (``symbol``, ``timeframe``, ``broker``, ``open_time``) so the admission
    module's own query is unchanged.
    """
    import duckdb  # noqa: PLC0415 -- venv interpreter (image duckdb < storage v999)

    def _lit(value: str) -> str:
        """SQL string literal for a value (single quotes doubled)."""
        return "'" + str(value).replace("'", "''") + "'"

    con = duckdb.connect(":memory:")
    con.execute("SET TimeZone='UTC'")
    csv_path = market.csv_root / f"{symbol}_{timeframe}_full.csv"
    has_csv = csv_path.exists()
    if has_csv:
        con.execute(
            """
            CREATE VIEW csv_bars AS
            SELECT CAST({symbol} AS VARCHAR) AS symbol,
                   CAST({timeframe} AS VARCHAR) AS timeframe,
                   CAST({broker} AS VARCHAR) AS broker,
                   CAST("Date" AS TIMESTAMP) AS open_time
            FROM read_csv({csv}, header = true, columns = {{
                'Date': 'TIMESTAMP', 'Open': 'DOUBLE', 'High': 'DOUBLE',
                'Low': 'DOUBLE', 'Close': 'DOUBLE', 'Volume': 'DOUBLE'}})
            """.format(symbol=_lit(symbol), timeframe=_lit(timeframe),
                       broker=_lit(data_admission.BROKER), csv=_lit(csv_path)))
    snap_path = (market.provenance or {}).get("snapshot_path")
    has_snap = bool(snap_path) and Path(snap_path).exists()
    if has_snap:
        con.execute(f"ATTACH {_lit(snap_path)} AS snap (READ_ONLY)")
        con.execute(
            """
            CREATE VIEW snap_bars AS
            SELECT symbol, timeframe, CAST({broker} AS VARCHAR) AS broker,
                   CAST(to_timestamp(timestamp_utc) AS TIMESTAMP) AS open_time
            FROM snap.bars WHERE symbol = {symbol} AND timeframe = {timeframe}
            """.format(broker=_lit(data_admission.BROKER),
                       symbol=_lit(symbol), timeframe=_lit(timeframe)))
    parts = []
    if has_csv:
        parts.append("csv_bars")
    if has_snap:
        parts.append("snap_bars")
    if not parts:
        raise SnapshotError(
            "full-window admission surface is EMPTY: neither the frozen CSV "
            f"({csv_path}) nor a duckdb snapshot is available")
    # UNION (not UNION ALL) dedupes the CSV/snapshot overlap on bar timestamp.
    con.execute("CREATE VIEW market_bars AS "
                + " UNION ".join(f"SELECT * FROM {p}" for p in parts))
    return con, {"csv_bars": has_csv, "snapshot_bars": has_snap,
                 "csv_path": str(csv_path) if has_csv else None,
                 "snapshot_path": snap_path if has_snap else None}


def zero_signal_lanes(cells: dict) -> list[str]:
    """Pure helper (I-14 guard): cell keys whose ``signal_count`` is zero.

    A cell that produced NO signals is a LOUD cycle failure -- it cannot
    discriminate a regime from a broken wiring, and a silently empty cell
    is indistinguishable from a genuinely quiet market.  Pure (no I/O, no
    globals) so it is directly unit-testable.
    """
    return sorted(key for key, cell in cells.items()
                  if int(cell.get("signal_count", 0)) == 0)


def init_market_source(market: MarketBars) -> None:
    global _MARKET_SOURCE
    _MARKET_SOURCE = market


def load_bars(timeframe: str, start: str, end: str, cap: int | None):
    if _MARKET_SOURCE is None:
        raise RuntimeError("market source not initialised: main() must call "
                           "init_market_source() before load_bars()")
    return _MARKET_SOURCE.load_window(timeframe, start, end, cap)


def admission_audit(rows: list, start: str, end: str, market: "MarketBars | None" = None,
                    now: datetime | None = None) -> dict:
    """E6-style admission audit over the actually-loaded rows (card ddc7e36f
    note 2): gap histogram under the weekend/maintenance closure convention,
    expected-vs-observed slot counts, AC2 tail freshness, and gap_ledger
    citation.  REPORTING, not gating: every hole is cited in the artifact,
    never papered over.  Under a bar cap the audit covers the walked rows
    (the same rows every metric below is computed on)."""
    lo = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    hi = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    times = [b.time for b in rows]
    first_ts, last_ts = (min(times), max(times)) if times else (None, None)
    date_bar_counts = Counter(t.date() for t in times)
    classes: Counter = Counter()
    unexpected_gaps: list[dict] = []
    prev = None
    for t in times:
        if prev is not None:
            gap_slots = int((t - prev).total_seconds() // (AUDIT_STEP_MIN * 60)) - 1
            if gap_slots > 0:
                span_counts: Counter = Counter()
                unexpected_slots: list[datetime] = []
                # A single-date <8-bar count can only justify a SHORT closure
                # (early-close holiday).  Long spans on such dates are feed
                # holes, not holidays -- the date count is self-referential
                # here (the hole empties its own date), so classify them as
                # unexpected_extended and cite them below (card ddc7e36f:
                # cite the hole, do not paper over it).
                short_span = gap_slots <= 12
                for k in range(1, gap_slots + 1):
                    s = prev + k * STEP
                    if _slot_in_weekend(s):
                        span_counts["weekend_closure"] += 1
                    elif _slot_in_maintenance(s):
                        span_counts["daily_maintenance"] += 1
                    elif not short_span:
                        span_counts["unexpected_extended"] += 1
                        unexpected_slots.append(s)
                    elif date_bar_counts.get(s.date(), 0) < 8:
                        span_counts["holiday_like"] += 1
                    else:
                        span_counts["unexpected_intraday"] += 1
                        unexpected_slots.append(s)
                classes.update(span_counts)
                if unexpected_slots:
                    unexpected_gaps.append({
                        "after_utc": prev.isoformat(), "until_utc": t.isoformat(),
                        "missing_slots": gap_slots,
                        "unexpected_slots": len(unexpected_slots),
                        "class": ("unexpected_extended" if
                                  span_counts.get("unexpected_extended") else
                                  "unexpected_intraday"),
                        "first_unexpected_utc": unexpected_slots[0].isoformat(),
                        "last_unexpected_utc": unexpected_slots[-1].isoformat()})
        prev = t
    calendar_slots = int((hi - lo).total_seconds() // (AUDIT_STEP_MIN * 60))
    expected_open_slots = sum(
        1 for k in range(calendar_slots)
        if not _slot_in_weekend(lo + k * STEP) and not _slot_in_maintenance(lo + k * STEP))
    now = now or datetime.now(timezone.utc)
    freshness = None
    if last_ts is not None:
        age_s = (now - last_ts).total_seconds()
        freshness = {"max_bar_age_hours": round(age_s / 3600.0, 2),
                     "gate_hours": FRESHNESS_MAX_AGE_H,
                     "fresh_within_gate": age_s <= FRESHNESS_MAX_AGE_H * 3600.0,
                     "mechanism_tie": ("the live writer upserts bars continuously into "
                                       "data/ayumi_market.duckdb (ADR 01f96f57); the "
                                       "snapshot taken at cycle start carries that tail")}
    ledger = (market.gap_ledger_rows("M15", int(lo.timestamp()), int(hi.timestamp()))
              if market is not None and market._con is not None else [])
    known_holes = [g for g in ledger if g["status"] in ("pending", "partial")]
    return {
        "window_start": start, "window_end": end, "bars_loaded": len(rows),
        "first_bar_utc": first_ts.isoformat() if first_ts else None,
        "last_bar_utc": last_ts.isoformat() if last_ts else None,
        "calendar_m15_slots": calendar_slots,
        "expected_open_slots_weekend_maintenance_model": expected_open_slots,
        "missing_slot_classification": dict(classes),
        "unexpected_gaps": unexpected_gaps,
        "holiday_like_dates": {d.isoformat(): n for d, n in date_bar_counts.items() if n < 8},
        "freshness": freshness,
        "gap_ledger_rows": ledger,
        "known_holes_cited": known_holes,
        "convention": ("E6 weekend/maintenance closure model ported from scripts/"
                       "rsi_e6_gap_truncation_audit.py (WINTER_MONTHS={1,2,3,11,12}; "
                       "Fri close 21/22 UTC, Sun reopen 23/22 UTC; Mon-Thu maintenance "
                       "21:00-21:59 UTC, plus hour 22 in EST months; Friday carries a "
                       "1h DST-transition slack). NOTE: the gap_ledger may LAG the bars "
                       "-- a ledger row with status partial/pending is cited even when "
                       "the bar-level audit finds the slots filled (drain bookkeeping, "
                       "card 8a13ef0c)."),
    }


# -- confluence registry ------------------------------------------------------
# family -> (factory callable, factor series fns, proposals).  Factor series are
# the per-bar constituents whose IS-window Pearson correlation must be <= 0.7
# for the two sources to count as independent (Stage B S5.1).
def _f_adx(bars, i):
    from forex_bot.factory.templates.indicators import adx
    return adx(bars[: i + 1], 14)

def _f_lbo_session(bars, i):
    # LBO trades the fixed 07:00-11:00 UTC London retest window (config
    # trade_start_utc/trade_end_utc); expose the same window as a factor
    # series for the S5.1 independence check.
    t = bars[i].time
    return 1.0 if 7 <= t.hour < 11 else 0.0

def _f_killzone(bars, i):
    from backtest.types import determine_session
    return 1.0 if determine_session(bars[i].time) in (
        determine_session.__globals__["SessionType"].LONDON,
        determine_session.__globals__["SessionType"].NY_AM,
        determine_session.__globals__["SessionType"].NY_PM) else 0.0

def _f_rsi(bars, i):
    from forex_bot.factory.templates.indicators import rsi
    return rsi([b.close for b in bars[: i + 1]], 14)

def _f_donch(bars, i):
    look = 24
    if i < look:
        return None
    window = bars[i - look : i]
    hi = max(b.high for b in window)
    close = bars[i].close
    return close - hi  # signed breakout pressure

def _f_mfi(bars, i):
    from forex_bot.factory.templates.indicators import mfi
    return mfi(bars[: i + 1], 14)

def _f_bw(bars, i):
    from forex_bot.factory.templates.indicators import bollinger
    closes = [b.close for b in bars[: i + 1]]
    bb = bollinger(closes, 20, 2.0)
    return bb["bandwidth_pct"] if bb else None

FAMILIES: dict[str, dict[str, Any]] = {
    "kz-adx": {
        "module": "forex_bot.factory.templates.strategies_confluence",
        "class": "KillzoneAdxConfluenceStrategy",
        "strategy_id": "kz-adx-v5",
        "factors": {"adx": _f_adx, "killzone": _f_killzone},
        "proposals": [
            {"label": "adx25", "diff": {"adx_threshold": 25.0},
             "hypothesis": "ADX floor 22->25 admits only strong-trend breakouts; cuts chop fakeouts."},
            {"label": "break12", "diff": {"breakout_lookback": 12},
             "hypothesis": "Deeper 12-bar break base raises breakout quality vs 8-bar noise breaks."},
        ],
    },
    "dc-rsi": {
        "module": "forex_bot.factory.templates.strategies_confluence",
        "class": "DonchianRsiRegimeStrategy",
        "strategy_id": "dc-rsi-v5",
        "factors": {"rsi": _f_rsi, "donchian_break": _f_donch},
        "proposals": [
            {"label": "floor58", "diff": {"rsi_regime_floor": 58.0},
             "hypothesis": "RSI regime floor 52->58 requires a stronger bull regime for longs."},
            {"label": "donch32", "diff": {"donchian_period": 32},
             "hypothesis": "32-bar Donchian channel filters minor channel breaks."},
        ],
    },
    "sq-vol": {
        "module": "forex_bot.factory.templates.strategies_confluence",
        "class": "SqueezeVolumeConfluenceStrategy",
        "strategy_id": "sq-vol-v5",
        "factors": {"mfi": _f_mfi, "bandwidth_pct": _f_bw},
        "proposals": [
            {"label": "mfi62", "diff": {"mfi_floor": 62.0},
             "hypothesis": "Higher MFI floor demands stronger flow confirmation on squeeze breaks."},
            {"label": "bw8", "diff": {"bw_percentile": 8.0},
             "hypothesis": "Tighter squeeze percentile (15->8) means only the tightest coils arm."},
        ],
    },
    # Cycle-3 (audit gap #2): onboard the registry's profitable-but-unwired
    # london_breakout_retest family (PF 2.07 under FTMO costs, docs/research/
    # strategy-registry.md §5 — cited as PRIOR, not reproduced on this cycle
    # export). Backtest/factory-loop only: proposals-only level (a), no live
    # engine or registry change. Strategy source stays byte-identical; the
    # runner constructs it via its own LondonBreakoutConfig (config_class).
    # Its per-day Asian-range cache makes the O(N)-per-day rescan ~480 scans
    # over the window, not O(N^2) per bar.
    "lbo": {
        "module": "forex_bot.strategies.london_breakout_retest",
        "class": "LondonBreakoutRetestStrategy",
        "config_module": "forex_bot.strategies.london_breakout_retest",
        "config_class": "LondonBreakoutConfig",
        "strategy_id": "lbo-v1",
        "factors": {"lbo_session": _f_lbo_session, "adx": _f_adx},
        "proposals": [
            {"label": "range15", "diff": {"min_asian_range_pips": 15.0},
             "hypothesis": "Asian-range floor 8->15 pips admits only expansion days; cuts thin-range fake breaks."},
            {"label": "buffer5", "diff": {"buffer_pips": 5.0},
             "hypothesis": "Breakout buffer 3->5 pips demands conviction beyond the range edge; fewer stop-run entries."},
        ],
    },
    # -- wave-6 families (ADDITIVE, card c09ae7b8) ---------------------------
    # The eight wave-6 templates already exist in main at
    # src/forex_bot/factory/templates/ (their slugs and grid rows live in
    # catalog_wave6.py).  They are wired HERE so the probe can measure them
    # against the every-bar baseline.  Every entry below is NEW: no existing
    # FAMILIES entry was edited, removed or reordered, and the certified
    # anchor cells (kz-adx / dc-rsi / sq-vol / lbo) are untouched.
    #
    # All eight strategies take a V2Config (V2StrategyBase) plus their own
    # constructor kwargs with DEFAULTS, so the probe's baseline cell (empty
    # diff) constructs each one with `cls(config=V2Config())` — no
    # config_module/config_class is needed for any of them.
    #
    # `proposals` is deliberately EMPTY: the wave-6 grid axes
    # (breakout_period, opening_range_bars, roc_threshold_pct, ...) are
    # FACTORY GRID parameters, not cycle proposals, and tuning them is out of
    # scope for this card.  `factors` are the existing module-level factor
    # series (no new factor functions were added) and exist so the runner's
    # factor-independence block can measure each family.
    "tf-donchian-h1": {
        "module": "forex_bot.factory.templates.donchian_trend_h1",
        "class": "DonchianTrendH1Strategy",
        "strategy_id": "tf-donchian-h1-v6",
        "factors": {"donchian_break": _f_donch, "rsi": _f_rsi},
        "proposals": [],
    },
    "session-london-bo": {
        "module": "forex_bot.factory.templates.session_breakout_london",
        "class": "LondonOpeningRangeBreakoutStrategy",
        "strategy_id": "session-london-bo-v6",
        "factors": {"lbo_session": _f_lbo_session, "adx": _f_adx},
        "proposals": [],
    },
    "mom-roc-ma": {
        "module": "forex_bot.factory.templates.momentum_roc_ma",
        "class": "RocMaMomentumStrategy",
        "strategy_id": "mom-roc-ma-v6",
        "factors": {"rsi": _f_rsi, "adx": _f_adx},
        "proposals": [],
    },
    "pullback-htf": {
        "module": "forex_bot.factory.templates.pullback_htf",
        "class": "HtfPullbackStrategy",
        "strategy_id": "pullback-htf-v6",
        "factors": {"donchian_break": _f_donch, "adx": _f_adx},
        "proposals": [],
    },
    "mr-quiet-h1": {
        "module": "forex_bot.factory.templates.meanrev_quiet_h1",
        "class": "QuietMeanRevH1Strategy",
        "strategy_id": "mr-quiet-h1-v6",
        "factors": {"bandwidth_pct": _f_bw, "rsi": _f_rsi},
        "proposals": [],
    },
    "session-ny-fade": {
        "module": "forex_bot.factory.templates.session_fade_ny",
        "class": "NyOpeningRangeFadeStrategy",
        "strategy_id": "session-ny-fade-v6",
        "factors": {"lbo_session": _f_lbo_session, "rsi": _f_rsi},
        "proposals": [],
    },
    "bo-atr-confirm": {
        "module": "forex_bot.factory.templates.breakout_atr_confirm",
        "class": "AtrConfirmedBreakoutStrategy",
        "strategy_id": "bo-atr-confirm-v6",
        "factors": {"donchian_break": _f_donch, "mfi": _f_mfi},
        "proposals": [],
    },
    "mr-prev-day-range": {
        "module": "forex_bot.factory.templates.meanrev_prev_day_range",
        "class": "PrevDayRangeMeanRevStrategy",
        "strategy_id": "mr-prev-day-range-v6",
        "factors": {"bandwidth_pct": _f_bw, "mfi": _f_mfi},
        "proposals": [],
    },
}


def _pearson(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 100:
        return None
    xs2, ys2 = zip(*pairs)
    mx, my = statistics.mean(xs2), statistics.mean(ys2)
    sxx = sum((x - mx) ** 2 for x in xs2)
    syy = sum((y - my) ** 2 for y in ys2)
    if sxx <= 0 or syy <= 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / (sxx * syy) ** 0.5


# -- ADX series (O(N), prefix-identical to the library function) --------------
def _adx_series(bars, period: int = 14) -> list[float | None]:
    """Wilder ADX series, identical to ``indicators.adx(bars[:i+1], period)``.

    ``adx()`` is prefix-consistent: its Wilder seed/sums and its DX seed
    depend only on the bars up to index i, so the per-bar series can be built
    incrementally instead of re-running the O(N) function per bar (O(N^2) over
    a window).  Equivalence against the library function is re-verified per
    window and recorded in the artifact (see ``_adx_series_equivalence``), so
    the fast path is measured, not assumed.
    """
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < 2 * period + 1:
        return out
    tr_s = pdm_s = mdm_s = 0.0
    dx_seed: list[float] = []
    value: float | None = None
    for b in range(1, n):
        hi, lo = bars[b].high, bars[b].low
        prev = bars[b - 1]
        tr = max(hi - lo, abs(hi - prev.close), abs(lo - prev.close))
        up = hi - prev.high
        down = prev.low - lo
        plus_dm = up if up > down and up > 0 else 0.0
        minus_dm = down if down > up and down > 0 else 0.0
        if b <= period:  # Wilder seed: the first `period` TR/DM values
            tr_s += tr
            pdm_s += plus_dm
            mdm_s += minus_dm
            continue
        tr_s = tr_s - tr_s / period + tr
        pdm_s = pdm_s - pdm_s / period + plus_dm
        mdm_s = mdm_s - mdm_s / period + minus_dm
        if tr_s <= 0:
            dx = 0.0
        else:
            pdi = 100.0 * pdm_s / tr_s
            mdi = 100.0 * mdm_s / tr_s
            denom = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0
        if len(dx_seed) < period:
            dx_seed.append(dx)
            if len(dx_seed) == period:
                value = sum(dx_seed) / period
        else:
            value = (value * (period - 1) + dx) / period
        out[b] = value
    return out


def _adx_series_equivalence(bars, series, period: int = 14, samples: int = 12) -> dict[str, Any]:
    """Prove the O(N) ADX series equals ``adx(bars[:i+1], period)``."""
    from forex_bot.factory.templates.indicators import adx as _lib_adx

    n = len(bars)
    if n < 2 * period + 1:
        return {"checked": 0, "max_abs_diff": None, "equivalent": None,
                "note": "window shorter than the ADX warmup (2*period+1 bars)"}
    idxs = sorted({min(n - 1, max(2 * period, int(round(k * (n - 1) / (samples + 1)))))
                   for k in range(1, samples + 1)})
    diffs: list[float] = []
    for i in idxs:
        ref = _lib_adx(bars[: i + 1], period)
        got = series[i]
        if ref is None or got is None:
            diffs.append(float("inf"))
            continue
        diffs.append(abs(ref - got))
    max_diff = max(diffs) if diffs else None
    return {"checked": len(idxs), "indices": idxs,
            "max_abs_diff": max_diff, "tolerance": 1e-9,
            "equivalent": bool(max_diff is not None and max_diff <= 1e-9)}


def _kz_gate_attribution(bars, adx_series, thresholds, lookbacks) -> dict[str, Any]:
    """Measure WHICH gate suppressed the kz-adx family (Rin finding 3).

    Counters run over exactly the bars the cell walked, so they are directly
    comparable with that cell's signal count: killzone bars, ADX>=threshold
    bars, their co-occurrence, the breakout gate alone, and the full gate
    conjunction (which must equal the emitted signal count).
    """
    from backtest.types import determine_session

    session_type = determine_session.__globals__["SessionType"]
    killzone_sessions = {session_type.LONDON, session_type.NY_AM, session_type.NY_PM}
    n = len(bars)
    kz = [determine_session(b.time) in killzone_sessions for b in bars]
    adx_ok: dict[int, list[bool]] = {}
    for thr in thresholds:
        adx_ok[thr] = [adx_series[i] is not None and adx_series[i] >= thr for i in range(n)]
    out: dict[str, Any] = {"bars": n, "killzone_bars": sum(kz),
                           "session_gate_bars_under_harness_path": None}
    out["session_gate_note"] = (
        "CYCLE-3 UPDATE: the cycle-2 harness-fidelity gap is CLOSED. Card 73cd78cd patched "
        "tournament.harness to set current_session=determine_session(bar.time), and this "
        "runner's walk_signals now does the same on the verdict path. The bar counts below "
        "are direct gate co-occurrence measurements over the window and now correspond "
        "1:1 with what the wired strategies can fire on.")
    for thr in thresholds:
        out[f"adx_ge_{int(thr)}_bars"] = sum(adx_ok[thr])
        out[f"killzone_and_adx_ge_{int(thr)}_bars"] = sum(
            1 for i in range(n) if kz[i] and adx_ok[thr][i])
    for lb in lookbacks:
        brk = [False] * n
        for i in range(lb + 1, n):
            window = bars[i - lb:i]  # prior `lb` bars, current bar excluded
            hi = max(b.high for b in window)
            lo = min(b.low for b in window)
            brk[i] = bars[i].close > hi or bars[i].close < lo
        out[f"break_{lb}_bars"] = sum(brk)
        for thr in thresholds:
            out[f"full_gate_adx{int(thr)}_break{lb}_bars"] = sum(
                1 for i in range(n) if kz[i] and adx_ok[thr][i] and brk[i])
    return out


# -- signal walk (F3 cached path; mirrors harness._extract_signals_from_strategy) --
def walk_signals(strategy_id: str, label: str, diff: dict, bars, session_aware: bool = False):
    import importlib
    from backtest.types import MarketState, TradeDirection, determine_session
    from tournament.strategy_indicator_cache import install_strategy_indicator_cache

    spec = FAMILIES[family_of(strategy_id)]
    mod = importlib.import_module(spec["module"])
    cls = getattr(mod, spec["class"])
    kwargs = dict(diff) if diff else {}
    if spec.get("config_class"):
        # Cycle-3: families whose strategy takes its own frozen config
        # dataclass (e.g. LondonBreakoutConfig) instead of V2Config. The
        # proposal diff IS the config diff — same inert-parameter guard
        # semantics as the V2Config kwargs path.
        cfg_mod = importlib.import_module(spec.get("config_module", spec["module"]))
        cfg_cls = getattr(cfg_mod, spec["config_class"])
        strategy = cls(config=cfg_cls(**kwargs))
    else:
        from forex_bot.factory.templates.strategies_v2 import V2Config
        strategy = cls(config=V2Config(), **kwargs)
    cache, restorer, summary = install_strategy_indicator_cache(strategy, spec["strategy_id"])
    signals: list[tuple[int, float, float, int]] = []
    t0 = time.perf_counter()
    try:
        window: list = []
        for i, bar in enumerate(bars):
            window.append(bar)
            cache.advance_bar(bar)
            if len(window) < 30:
                continue  # warm-up, matches harness convention
            # Cycle-3 (card 73cd78cd post-merge condition): session wiring is
            # LIVE on the VERDICT path. tournament.harness populates
            # MarketState.current_session from the bar timestamp; this runner
            # now does the same on every walk, so baselines, proposals and the
            # LBO family are all session-aware. The session_probe in main() is
            # a CROSS-CHECK of the same wiring, no longer a counterfactual
            # (the pre-fix runner left current_session unset here, which made
            # the kz-adx family structurally emit zero signals).
            state = MarketState(bars=window, current_session=determine_session(bar.time))
            sig = strategy.evaluate(state)
            if sig is not None and sig.direction in (TradeDirection.LONG, TradeDirection.SHORT):
                signals.append((i, float(sig.stop_loss), float(sig.take_profit_1),
                                1 if sig.direction == TradeDirection.LONG else -1))
    finally:
        restorer.__exit__(None, None, None)
    return signals, {"cache_patched": summary.patched, "cache_skipped": summary.skipped,
                     "walk_seconds": round(time.perf_counter() - t0, 2),
                     "session_aware": session_aware}


def family_of(strategy_id: str) -> str:
    return strategy_id.split("/")[0]


# -- trades + metrics ---------------------------------------------------------
def run_cell(strategy_id: str, label: str, diff: dict, timeframe: str, window: str, cap,
             trade_sink: list | None = None):
    """Run one cell; when ``trade_sink`` is a list, ALSO append one per-trade
    row per closed trade (card 1b852817 Part A).  Emission is additive: it
    consumes (bars, signals, trades, cost model) already produced and never
    alters any aggregate — pinned by tests/unit/rsi_v2/test_per_trade_emission.py."""
    from tournament.harness import _simulate_trades, cost_model_for

    bars, bmeta = load_bars(timeframe, *WINDOWS[window], cap)
    signals, walk_meta = walk_signals(strategy_id, label, diff, bars)
    frame_cols = {
        "open": [b.open for b in bars], "high": [b.high for b in bars],
        "low": [b.low for b in bars], "close": [b.close for b in bars],
    }

    # Proposal-space exit geometry (card def77262): ONE helper shared with
    # run_cell_v2 computes the target from the stop; a tp1_r below the owner
    # floor RR_FLOOR is refused before scoring. DEFAULT GEOMETRY: TP1 = 1R
    # while TARGET_FLOOR_ON is False; RR_FLOOR since the card-438e44cd
    # flip (True): this knob lives ONLY in the
    # proposal evaluator, never in the live engine, strategy logic, or
    # default exits.
    signals, loop_geometry = apply_loop_target(diff, signals, frame_cols["close"])

    class _ILoc:
        def __init__(self, v): self.v = v
        def __getitem__(self, i): return self.v[i]

    class _Col:
        def __init__(self, v):
            self.v = v
            self.iloc = _ILoc(v)
        def __getitem__(self, i): return self.v[i]
        def __len__(self): return len(self.v)

    class _Frame:
        def __init__(self, cols): self.c = cols
        def __getitem__(self, k): return _Col(self.c[k])
        def __len__(self): return len(self.c["close"])

    trades = _simulate_trades(_Frame(frame_cols), signals,
                              cost_model=cost_model_for(SYMBOL),
                              risk_per_trade=RISK_PER_TRADE, rr_target=RR_FLOOR)
    sig_by_bar = {int(s[0]): s for s in signals}
    mfe_r = [_mfe_r(bars, t, sig_by_bar) for t in trades]
    mfe_r_excl_exit = [_mfe_r(bars, t, sig_by_bar, include_exit_bar=False) for t in trades]
    if trade_sink is not None:
        cost_model = cost_model_for(SYMBOL)
        for _t, _m in zip(trades, mfe_r):
            trade_sink.append(PTE.build_trade_row(
                cell_id=f"{strategy_id}@{window}",
                family=family_of(strategy_id), symbol=SYMBOL, timeframe=timeframe,
                window=window, bars=bars, sig=sig_by_bar[int(_t["entry_bar"])],
                trade=_t, mfe_r=_m,
                mae_r=PTE.true_mae_r(bars, _t, sig_by_bar),
                cost_model=cost_model, risk_per_trade=RISK_PER_TRADE,
                code_commit=PTE.repo_commit()))
    outcomes_r = [t["pnl_fraction"] / RISK_PER_TRADE for t in trades]
    outcomes_r_gross = [t["pnl_fraction_gross"] / RISK_PER_TRADE for t in trades]
    wins = [r for r in outcomes_r if r > 0]
    losses = [r for r in outcomes_r if r <= 0]
    gross_profit = sum(r for r in wins)
    gross_loss = -sum(r for r in losses)
    # What the SIMULATED exit model actually books (TP1 = 1R by the family
    # geometry): the reward the trade can CAPTURE, vs the bar-extreme MFE
    # above, which is the excursion the setup OFFERS.
    gross_wins = [r for r in outcomes_r_gross if r > 0]
    exit_mix: dict[str, int] = {}
    for t in trades:
        exit_mix[t["exit_reason"]] = exit_mix.get(t["exit_reason"], 0) + 1
    n_exit_bar_only = sum(1 for a, b in zip(mfe_r, mfe_r_excl_exit) if a > 0 and b == 0)
    mfe_excl_nonzero = [b for b in mfe_r_excl_exit if b > 0]
    cell = {
        "strategy_id": strategy_id, "label": label or "baseline", "timeframe": timeframe,  # noqa: E501
        "window": window, "bars": bmeta,
        "signal_count": len(signals),
        "trades": {"count": len(trades), "win_rate": (len(wins) / len(trades)) if trades else None,
                   "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
                   "expectancy_r": statistics.mean(outcomes_r) if outcomes_r else None,
                   "mean_win_r": statistics.mean(wins) if wins else None,
                   "mean_loss_r": statistics.mean(losses) if losses else None,
                   "all_cost_modeled": bool(trades) and all(t["cost_modeled"] for t in trades)},
        "expected_move_r": _dist(mfe_r),
        "expected_move_basis": "true_mfe_r (bar highs/lows over the trade's life)",
        "expected_move_r_excl_exit_bar": _dist(mfe_r_excl_exit),
        "expected_move_basis_excl_exit_bar": ("true_mfe_r excluding the exit bar "
                                              "(sensitivity: intrabar exits make the "
                                              "exit-bar-inclusive MFE an upper bound)"),
        "mfe_exit_bar_attribution": {
            "trades": len(trades),
            "trades_with_mfe_gt_0": sum(1 for v in mfe_r if v > 0),
            "trades_whose_measured_excursion_is_exit_bar_only": n_exit_bar_only,
            "share_exit_bar_only": (round(n_exit_bar_only / len(trades), 4) if trades else None),
            "mean_mfe_excl_exit_bar_nonzero_subset": (round(statistics.mean(mfe_excl_nonzero), 4)
                                                       if mfe_excl_nonzero else None),
            "note": ("an intrabar SL/TP exit leaves the intrabar order unknown, so the exit "
                     "bar's extreme may post-date the exit: the exit-bar-inclusive MFE is an "
                     "UPPER BOUND on the realised excursion"),
        },
        "capturable_reward": {
            "mean_gross_win_r": (round(statistics.mean(gross_wins), 4) if gross_wins else None),
            "mean_gross_loss_r": (round(statistics.mean([r for r in outcomes_r_gross if r <= 0]), 4)
                                  if losses else None),
            "exit_reason_mix": exit_mix,
            "note": ("what the simulated exit model books: the family's TP1 is 1R by geometry "
                     "(SL distance = TP1 distance), so a captured win is +1R gross. The MFE "
                     "above is the excursion OFFERED, which the TP1 exit does not capture."),
        },
        "realised_outcome_r": _dist(outcomes_r),
        "inert_identity": _sha(_identity_payload(bars, signals, trades)),
        "inert_identity_components": ["signals", "orders", "fills", "exits"],
        "walk": walk_meta,
        "loop_geometry": loop_geometry,
    }
    return cell, (bars, frame_cols)


def _identity_payload(bars, signals, trades) -> dict[str, Any]:
    """K7.3 inert-parameter guard identity: (signals, orders, fills, exits).

    The guard compares a diff against its baseline; hashing only signals and
    exits (the previous shape) left orders/fills unhashed while the verdict
    string claimed all four were compared.  Orders/fills are reconstructed
    from the signal tuple plus the entry bar's close, which is exactly what
    the simulator fills at.
    """
    sig_by_bar = {int(s[0]): s for s in signals}
    orders: list[tuple] = []
    fills: list[tuple] = []
    exits: list[tuple] = []
    for t in trades:
        i0 = int(t["entry_bar"])
        sig = sig_by_bar.get(i0)
        direction = int(sig[3]) if sig else 0
        entry_price = round(float(bars[i0].close), 9) if 0 <= i0 < len(bars) else None
        sl = round(float(sig[1]), 9) if sig else None
        tp = round(float(sig[2]), 9) if sig else None
        orders.append((i0, direction, entry_price, sl, tp))
        fills.append((i0, direction, entry_price))
        exits.append((i0 + int(t["bars_held"]), t["exit_reason"], int(t["bars_held"]),
                      round(float(t["pnl_fraction"]), 9)))
    sig_payload = [[int(s[0]), round(float(s[1]), 9), round(float(s[2]), 9), int(s[3])]
                   for s in signals]
    return {"signals": sig_payload, "orders": orders, "fills": fills, "exits": exits}


def _dist(values):
    if not values:
        return {"n": 0}
    s = sorted(values)
    n = len(s)
    q = lambda p: s[min(n - 1, int(p * n))]
    return {"n": n, "mean": round(statistics.mean(s), 4),
            "std": round(statistics.pstdev(s), 4),
            "p10": round(q(0.10), 4), "p25": round(q(0.25), 4), "p50": round(q(0.50), 4),
            "p75": round(q(0.75), 4), "p90": round(q(0.90), 4)}


def _mfe_r(bars, trade, sig_by_bar, include_exit_bar: bool = True):
    """TRUE maximum favourable excursion of one trade, in R units (1R = stop distance).

    Expected-move-if-right model (Owner direction, ratified bar §Direction):
    reward is the move the setup offers, risk is the 1R stop -> R:R = E[MFE]/1R.

    MFE is the most favourable price REACHED during the trade's life, taken
    from the bar extremes (highs for longs, lows for shorts) -- NOT the realised
    or clipped P&L.  The trade is filled at the entry bar's CLOSE, so that
    bar's own high/low precede the fill and are excluded; the scan runs from
    the bar after the entry bar through the exit bar inclusive.

    ``include_exit_bar=False`` drops the exit bar: when the exit was intrabar
    (SL/TP), that bar's opposite extreme may post-date the exit, so the
    exit-bar-inclusive number is an UPPER bound on the true excursion.  The
    stricter variant is carried as a sensitivity on the R:R floor check.

    The previous implementation returned ``max(gross_pnl / risk, 0)`` -- the
    clipped REALISED move -- which made the R:R input a function of the exit
    rule instead of the setup's opportunity, and made the R:R-vs-floor check
    unfailable in practice.  Dead locals from that version are gone.
    """
    i0 = int(trade["entry_bar"])
    sig = sig_by_bar.get(i0)
    if sig is None:
        return 0.0
    sl_price = float(sig[1])
    direction = int(sig[3])
    entry_price = float(bars[i0].close)
    risk = abs(entry_price - sl_price)
    if risk <= 0:
        return 0.0
    exit_bar = min(i0 + max(int(trade["bars_held"]), 0), len(bars) - 1)
    window = bars[i0 + 1: exit_bar + 1] if include_exit_bar else bars[i0 + 1: exit_bar]
    if not window:
        return 0.0
    if direction >= 0:
        favourable = max(b.high for b in window) - entry_price
    else:
        favourable = entry_price - min(b.low for b in window)
    return round(max(favourable, 0.0) / risk, 4)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/rsi/cycle-003-review.json")
    ap.add_argument("--max-bars", type=int, default=None,
                    help="per-cell bar cap (default 8000); MUTUALLY EXCLUSIVE with "
                         "--full-window")
    ap.add_argument("--full-window", action="store_true",
                    help="EXPERIMENT PATH (card 88900271): walk the FULL in-sample "
                         "window -- NO bar cap at all -- and gate the run through "
                         "data_admission.assert_admitted(conn, SYMBOL, 'M15', "
                         "full_window=True) BEFORE any cell runs (fail-loud on "
                         "refusal). The bar-count floor is bypassed (loud "
                         "FULL-WINDOW-BYPASS statement) while the honest "
                         "MIN_WINDOW_MONTHS time-depth floor is retained. "
                         "CALLER CONTRACT: experiment dispatch callers must pass "
                         "full_window=True and effective_n_trials EXPLICITLY and "
                         "must state the walked window in the experiment ledger's "
                         "conditions record.")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--allow-zero-signals", action="store_true",
                    help="explicitly WAIVE the I-14 zero-signal guard: cells that "
                         "produced no signals are recorded in the review JSON as a "
                         "waived marker instead of failing the cycle (exit 0)")
    ap.add_argument("--cycle-id", default=None,
                    help="cycle identity recorded in the review JSON (AC4: --cycle-id > "
                         "RSI_CYCLE_ID env > legacy default '" + CYCLE_ID_DEFAULT + "')")
    ap.add_argument("--bars-source", choices=("duckdb-snapshot", "csv"),
                    default="duckdb-snapshot",
                    help="duckdb-direct snapshot is canonical (card ddc7e36f); "
                         "csv is fallback-only")
    ap.add_argument("--csv-justification", default="",
                    help="REQUIRED non-empty with --bars-source csv: why the duckdb "
                         "snapshot is unusable for this run")
    ap.add_argument("--no-trade-emission", action="store_true",
                    help="disable per-trade JSONL emission (card 1b852817 Part A; "
                         "emission is additive and never changes cell aggregates)")
    args = ap.parse_args()
    trade_rows: list[dict] = []
    # --max-bars and --full-window are MUTUALLY EXCLUSIVE (loud argparse error
    # when both are given): a capped walk and a full-window walk are different
    # experiments and the review JSON must state exactly which one ran.
    if args.full_window and args.max_bars is not None:
        ap.error("--full-window and --max-bars are mutually exclusive: a "
                 "full-window walk applies NO bar cap")
    if args.full_window and args.smoke:
        ap.error("--full-window and --smoke are mutually exclusive: --smoke "
                 "truncates the window to 300 bars, --full-window walks the "
                 "whole window")
    full_window = bool(args.full_window)
    # Default path is byte-identical to current main: cap 8000, smoke 300.
    cap: int | None = (None if full_window
                       else (300 if args.smoke
                             else (args.max_bars if args.max_bars is not None
                                   else DEFAULT_MAX_BARS)))
    cycle_id, cycle_id_source = _resolve_cycle_id(args.cycle_id)
    market = MarketBars(source=args.bars_source, csv_justification=args.csv_justification)
    init_market_source(market)
    print(f"[source] {args.bars_source} cycle_id={cycle_id} ({cycle_id_source}) "
          f"snapshot={market.provenance['snapshot_path'] if market.provenance else 'n/a'}",
          flush=True)

    # ── Full-window admission gate (card 88900271) ────────────────────────────
    # The aa278334 full_window override finally has a PRODUCTION caller: with
    # --full-window the run is gated through data_admission.assert_admitted()
    # BEFORE any cell runs.  Fail-loud: a refusal aborts the cycle (the review
    # JSON is still written so the refusal is auditable).
    full_window_admission: dict[str, Any] | None = None
    admission_conn = None
    if full_window:
        admission_conn, admission_surface = _build_full_window_admission_connection(
            market)
        try:
            status = data_admission.assert_admitted(
                admission_conn, SYMBOL, "M15", full_window=True)
        except data_admission.DataDepthError as exc:
            full_window_admission = {
                "full_window": True,
                "admitted": False,
                "error": str(exc),
                "surface": admission_surface,
            }
            print(f"[admission] FULL-WINDOW REFUSED for {SYMBOL}/M15: {exc}",
                  flush=True)
        else:
            full_window_admission = {
                "full_window": True,
                "admitted": bool(status.passed),
                "status_summary": status.summary(),
                "bar_count": status.bar_count,
                "window_months": status.window_months,
                "window_start": (status.first_bar.isoformat()
                                 if status.first_bar else None),
                "window_end": (status.last_bar.isoformat()
                               if status.last_bar else None),
                "bypass_statement": next(
                    (r for r in status.reasons
                     if r.startswith(data_admission.FULL_WINDOW_BYPASS_PREFIX)),
                    None),
                "reasons": list(status.reasons),
                "surface": admission_surface,
            }
            print(f"[admission] FULL-WINDOW OK {SYMBOL}/M15: {status.summary()}",
                  flush=True)
        finally:
            if admission_conn is not None:
                admission_conn.close()

    # I-14 refusal (card 88900271): the admission gate is fail-loud BEFORE any
    # cell runs -- a refused full-window walk must not produce a single
    # (misleading) metric.  The refusal IS still recorded in the review JSON
    # so it is auditable, and main() returns non-zero.
    if full_window and not (full_window_admission or {}).get("admitted", False):
        refusal_review = {
            "schema": "rsi_cycle_review_v2",
            "cycle_id": cycle_id,
            "cycle_id_source": cycle_id_source,
            "card": "4864096b-2c8a-4d1f-81f9-46b203be33f6",
            "stage": "B", "autonomy_level": "(a) proposals-only",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "symbol": SYMBOL, "timeframes": ["M15"],
            "bar_cap_per_cell": None,
            "full_window": True,
            "full_window_admission": full_window_admission,
            "cells": {},
            "proposals": [],
            "cycle_findings": {
                "inert_parameter_guard_fails": [],
                "zero_signal_lanes": [],
                "loud_fail": True,
                "admission_refused": True,
                "holdout_data_holes": {},
            },
            "data_source": {"source": args.bars_source,
                            "snapshot": market.provenance},
        }
        out_refusal = REPO_ROOT / args.out
        out_refusal.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(out_refusal, json.dumps(refusal_review, indent=2) + "\n")
        market.close()
        print(f"[done] wrote {out_refusal} ADMISSION-REFUSED (no cells run)")
        return 2

    cells: dict[str, Any] = {}
    plans = []
    for fam, spec in FAMILIES.items():
        plans.append((fam, "baseline", {}))
        for p in spec["proposals"]:
            plans.append((fam, p["label"], p["diff"]))
    for fam, label, diff in plans:
        sid = fam if label == "baseline" else f"{fam}/{label}"
        for window in WINDOWS:
            key = f"{sid}@{window}"
            t0 = time.perf_counter()
            cell, _ctx = run_cell(sid, label, diff, "M15", window, cap,
                                  trade_sink=None if args.no_trade_emission else trade_rows)
            cell["seconds"] = round(time.perf_counter() - t0, 1)
            cells[key] = cell
            print(f"[cell] {key} trades={cell['trades']['count']} "
                  f"expR={cell['trades']['expectancy_r']} {cell['seconds']}s", flush=True)

    # I-14 zero-signal guard (card 88900271): a cell that produced NO signals
    # cannot discriminate a regime from a broken wiring.  The lanes are
    # computed HERE (right after the cells loop) and recorded in the review
    # JSON; the cycle itself still finishes so the review JSON is written and
    # the finding is auditable -- main() returns non-zero at the end unless
    # --allow-zero-signals waives it.
    zero_lanes = zero_signal_lanes(cells)

    if not args.no_trade_emission:
        _out = Path(args.out)
        trades_path = _out.with_name(_out.stem.replace("-review", "") + "-trades.jsonl")
        n_rows = PTE.write_rows(trades_path, trade_rows)
        print(f"[emission] {n_rows} per-trade rows -> {trades_path}", flush=True)

    # per-window bars (loaded once, reused by independence + attribution)
    window_bars: dict[str, Any] = {}
    for window in WINDOWS:
        bars_w, meta_w = load_bars("M15", *WINDOWS[window], cap)
        window_bars[window] = bars_w
        window_bars[f"meta_{window}"] = meta_w

    # E6-style admission audit over the actually-loaded rows (card ddc7e36f
    # note 2): gap audit + weekend/maintenance convention + gap_ledger
    # citation + AC2 freshness.  Reporting, not gating; holes are CITED.
    admission: dict[str, Any] = {
        window: admission_audit(window_bars[window], *WINDOWS[window], market=market)
        for window in WINDOWS
    }
    for window, rep in admission.items():
        fresh = rep["freshness"]
        mc = rep["missing_slot_classification"]
        n_unexpected = mc.get("unexpected_intraday", 0) + mc.get("unexpected_extended", 0)
        print(f"[admission] {window} bars={rep['bars_loaded']} "
              f"unexpected_slots={n_unexpected} "
              f"tail_age={fresh['max_bar_age_hours'] if fresh else 'n/a'}h "
              f"({'' if fresh and fresh['fresh_within_gate'] else 'NOT '}within "
              f"{FRESHNESS_MAX_AGE_H}h gate)", flush=True)

    # factor independence (IS window, per family)
    bars_is = window_bars["IS"]
    adx_series_is = _adx_series(bars_is, 14)
    independence = {}
    for fam, spec in FAMILIES.items():
        names = list(spec["factors"])
        if fam == "kz-adx":
            # ADX factor from the O(N) series (identical to adx(bars[:i+1], 14);
            # equivalence re-proved below and recorded in the artifact).
            xs = adx_series_is
            ys = [spec["factors"]["killzone"](bars_is, i) for i in range(len(bars_is))]
        else:
            xs = [spec["factors"][names[0]](bars_is, i) for i in range(len(bars_is))]
            ys = [spec["factors"][names[1]](bars_is, i) for i in range(len(bars_is))]
        r = _pearson(xs, ys)
        independence[fam] = {"factors": names, "pearson_r": (round(r, 4) if r is not None else None),
                            "independent": r is not None and abs(r) <= CORR_LIMIT}

    # gate attribution for the kz-adx family (Rin finding 3): MEASURE which
    # gate suppressed the signals instead of asserting it.
    kz_thresholds = [22.0, 25.0]
    kz_lookbacks = [8, 12]
    gate_windows: dict[str, Any] = {}
    adx_equivalence: dict[str, Any] = {}
    for window in WINDOWS:
        bars_w = window_bars[window]
        series_w = _adx_series(bars_w, 14)
        adx_equivalence[window] = _adx_series_equivalence(bars_w, series_w, 14)
        gate_windows[window] = _kz_gate_attribution(bars_w, series_w, kz_thresholds, kz_lookbacks)
    # cross-check: the full-gate bar count must equal the cell's signal count
    kz_cross: dict[str, Any] = {}
    for window in WINDOWS:
        for label, thr, lb in (("baseline", 22, 8), ("adx25", 25, 8), ("break12", 22, 12)):
            key = f"kz-adx@{window}" if label == "baseline" else f"kz-adx/{label}@{window}"
            full = gate_windows[window][f"full_gate_adx{int(thr)}_break{lb}_bars"]
            kz_cross[f"{label}@{window}"] = {
                "full_gate_bars": full,
                "cell_signal_count": cells[key]["signal_count"],
                "match": full == cells[key]["signal_count"],
            }
    # DIAGNOSTIC probe (NOT a verdict input): how many signals the kz-adx
    # Cycle-3: cross-check of the session wiring (now live on the verdict
    # path).  In cycle-2 this probe measured what the kz-adx family would emit
    # IF the harness gap were patched; card 73cd78cd patched it, and the
    # expected post-merge counts are validated in the cycle-3 report.
    session_probe: dict[str, Any] = {}
    for window in WINDOWS:
        bars_w = window_bars[window]
        for label, thr, lb in (("baseline", 22, 8), ("adx25", 25, 8), ("break12", 22, 12)):
            diff = {}
            if label == "adx25":
                diff = {"adx_threshold": 25.0}
            elif label == "break12":
                diff = {"breakout_lookback": 12}
            sid = "kz-adx" if label == "baseline" else f"kz-adx/{label}"
            sigs, meta = walk_signals(sid, label, diff, bars_w, session_aware=True)
            session_probe[f"{label}@{window}"] = {
                "signal_count": len(sigs),
                "signal_hash": _sha([[int(s[0]), round(float(s[1]), 9), round(float(s[2]), 9),
                                      int(s[3])] for s in sigs]),
                "walk_seconds": meta["walk_seconds"],
            }
    for window in WINDOWS:
        base_hash = session_probe[f"baseline@{window}"]["signal_hash"]
        for label in ("adx25", "break12"):
            key = f"{label}@{window}"
            session_probe[key]["identical_to_baseline_signals"] = (
                session_probe[key]["signal_hash"] == base_hash)
    gate_attribution = {
        "family": "kz-adx",
        "gates": "killzone (LONDON/NY_AM/NY_PM) AND adx>=threshold AND close breaks the prior N-bar range",
        "windows": gate_windows,
        "full_gate_vs_signal_count_cross_check": kz_cross,
        "adx_series_equivalence_vs_library": adx_equivalence,
        "session_aware_probe": {
            "purpose": ("CROSS-CHECK ONLY since cycle-3: the verdict path in "
                        "walk_signals now populates MarketState.current_session on "
                        "every walk (card 73cd78cd harness fix mirrored). These "
                        "counts re-derive the same session-aware wiring; no verdict "
                        "is derived from this probe block itself."),
            "results": session_probe,
        },
    }

    # proposals
    floor_anchor = _rr_floor_anchor()
    proposals = []
    for fam, spec in FAMILIES.items():
        base_oos = cells[f"{fam}@OOS"]
        for p in spec["proposals"]:
            pid = f"P-{fam}/{p['label']}-M15"
            var_oos = cells[f"{fam}/{p['label']}@OOS"]
            var_is = cells[f"{fam}/{p['label']}@IS"]
            d_exp = (var_oos["trades"]["expectancy_r"] or 0) - (base_oos["trades"]["expectancy_r"] or 0)
            d_pf = (var_oos["trades"]["profit_factor"] or 0) - (base_oos["trades"]["profit_factor"] or 0)
            n_oos = var_oos["trades"]["count"]
            # inert-parameter guard (K7.3): (signals, orders, fills, exits) tuple equality
            inert = var_oos["inert_identity"] == base_oos["inert_identity"] and \
                    var_is["inert_identity"] == cells[f"{fam}@IS"]["inert_identity"]
            # R:R floor (Owner-owned): expected move if right = mean IS TRUE MFE in R; risk = 1R
            mfe_mean = var_is["expected_move_r"].get("mean")
            mfe_n = var_is["expected_move_r"].get("n", 0)
            rr = round(mfe_mean, 4) if mfe_mean is not None else None
            # sensitivity: same statistic with the exit bar excluded
            mfe_mean_excl = var_is.get("expected_move_r_excl_exit_bar", {}).get("mean")
            rr_excl = round(mfe_mean_excl, 4) if mfe_mean_excl is not None else None
            # the reward the simulated exit model actually books (TP1 = 1R)
            capturable_r = var_is.get("capturable_reward", {}).get("mean_gross_win_r")
            capturable_rr = round(capturable_r, 4) if capturable_r is not None else None
            rr_ok = capturable_rr is not None and capturable_rr >= RR_FLOOR
            # K9 calibration: IS-derived expected move vs OOS realised TRUE MFE.
            # Statistic is the MEAN (the old median-of-clipped-realised-R was
            # degenerate: every median was 0.0, so the check could never fail).
            # Below CALIB_MIN_N on either side the check is OMITTED (not failed).
            n_is_mfe = var_is["expected_move_r"].get("n", 0)
            n_oos_mfe = var_oos["expected_move_r"].get("n", 0)
            cal_performed = n_is_mfe >= CALIB_MIN_N and n_oos_mfe >= CALIB_MIN_N
            cal_delta = None
            cal_delta_p75 = None
            cal_ok = None
            cal_omitted = None
            if cal_performed:
                cal_delta = round(var_oos["expected_move_r"]["mean"] - var_is["expected_move_r"]["mean"], 4)
                cal_delta_p75 = round(var_oos["expected_move_r"]["p75"] - var_is["expected_move_r"]["p75"], 4)
                cal_ok = abs(cal_delta) <= CALIB_TOL_R
            else:
                cal_omitted = (f"n<{CALIB_MIN_N} (IS n={n_is_mfe}, OOS n={n_oos_mfe}) - "
                               "calibration check OMITTED, not failed")
            indep_ok = independence[fam]["independent"]
            reasons = []
            if d_exp < 0.10: reasons.append(f"dExp {d_exp:+.3f}R < +0.10R")
            if n_oos < 30: reasons.append(f"OOS trades {n_oos} < 30")
            if d_pf < 0: reasons.append(f"dPF {d_pf:+.3f} < 0")
            if inert: reasons.append("INERT-PARAMETER-GUARD: identical (signals,orders,fills,exits) tuple vs baseline")
            if capturable_rr is None:
                reasons.append("R:R unavailable (no IS gross wins to measure capturable reward)")
            elif not rr_ok:
                reasons.append(f"capturable R:R {capturable_rr} < floor {RR_FLOOR} (offered MFE {rr}, context only)")
            if cal_ok is False:
                reasons.append(f"expected-move miscalibrated (dMean {cal_delta}R > tol {CALIB_TOL_R}R)")
            if not indep_ok: reasons.append("constituents correlated > 0.7 — not independent factors")
            verdict = "pass/bar-met" if not reasons else "block/bar-unmet<" + "; ".join(reasons) + ">"
            proposal = {
                "proposal_id": pid, "family": fam, "strategy_id": spec["strategy_id"],
                "timeframe": "M15",
                "parameter_diff": p["diff"], "hypothesis": p["hypothesis"],
                "in_sample": {"window": WINDOWS["IS"], **var_is["bars"], **var_is["trades"],
                              "expected_move_r": var_is["expected_move_r"],
                              "expected_move_basis": var_is["expected_move_basis"]},
                "out_of_sample": {"window": WINDOWS["OOS"], **var_oos["bars"], **var_oos["trades"],
                                  "expected_move_r": var_oos["expected_move_r"],
                                  "expected_move_basis": var_oos["expected_move_basis"]},
                "baseline_oos": {"expectancy_r": base_oos["trades"]["expectancy_r"],
                                 "profit_factor": base_oos["trades"]["profit_factor"],
                                 "trades": base_oos["trades"]["count"]},
                "deltas": {"d_expectancy_r": round(d_exp, 4), "d_profit_factor": round(d_pf, 4),
                           "d_trades": n_oos - base_oos["trades"]["count"]},
                "rr_check": {"floor": RR_FLOOR, "floor_source": RR_FLOOR_SOURCE,
                             "floor_version_hash": floor_anchor["version_hash"],
                             "floor_version_hash_basis": floor_anchor["version_hash_basis"],
                             "floor_source_file": floor_anchor["source_file"],
                             "floor_source_line": floor_anchor["source_line"],
                             "expected_rr": rr, "expected_rr_n": mfe_n,
                             "expected_rr_statistic": "mean TRUE MFE-R over IS trades",
                             "met": rr_ok,
                             "reading_note": ("TWO readings, both reported: (i) expected_rr = mean "
                                              "bar-extreme true MFE-R over IS trades = the reward "
                                              "the setup OFFERS; (ii) capturable_reward_rr = the "
                                              "reward the simulated exit model actually books "
                                              "(TP1 = 1R by geometry). Owner ruling (b) 2026-11-10: the "
                                              "GATE reads reading (ii), capturable_reward_rr; reading "
                                              "(i), expected_rr, is CONTEXT only."),
                             "capturable_reward_rr": capturable_rr,
                             "capturable_reward_basis": var_is.get("capturable_reward", {}).get("note"),
                             "excl_exit_bar_variant": {
                                 "expected_rr": rr_excl,
                                 "met": (rr_excl is not None and rr_excl >= RR_FLOOR),
                                 "note": ("NOT an alternative R:R input: this variant is 0 by "
                                          "construction for trades that exit within one bar "
                                          "(see mfe_exit_bar_attribution), so it measures only "
                                          "the excursion BEFORE the exit bar, not the setup's "
                                          "offer. Reported for transparency."),
                             }},
                "expected_move_calibration": {"statistic": "mean true MFE-R",
                                              "is_mean_r": var_is["expected_move_r"].get("mean"),
                                              "oos_mean_r": var_oos["expected_move_r"].get("mean"),
                                              "delta_r": cal_delta,
                                              "is_p75_r": var_is["expected_move_r"].get("p75"),
                                              "oos_p75_r": var_oos["expected_move_r"].get("p75"),
                                              "delta_p75_r": cal_delta_p75,
                                              "n_is": n_is_mfe, "n_oos": n_oos_mfe,
                                              "tolerance_r": CALIB_TOL_R, "min_n": CALIB_MIN_N,
                                              "performed": cal_performed, "calibrated": cal_ok,
                                              "omitted_reason": cal_omitted},
                "confluence_independence": independence[fam],
                "inert_parameter_guard": {"triggered": inert,
                                          "identity_components": ["signals", "orders", "fills", "exits"],
                                          "identity_hash_variant": var_oos["inert_identity"],
                                          "identity_hash_baseline": base_oos["inert_identity"]},
                "verdict": verdict,
                "rollback_note": "revert to family shipped defaults; the diff is the only proposed change; nothing applied or merged (level (a)).",
            }
            if fam == "kz-adx":
                proposal["gate_attribution"] = {
                    "IS": gate_windows["IS"], "OOS": gate_windows["OOS"],
                    "note": "counters measured over exactly the bars this cell walked",
                }
            proposals.append(proposal)
    proposals.sort(key=lambda pr: (pr["out_of_sample"]["expectancy_r"] or -9), reverse=True)

    inert_hits = [p["proposal_id"] for p in proposals if p["inert_parameter_guard"]["triggered"]]
    data_source = {
        "source": args.bars_source,
        "card": "ddc7e36f-a677-46d0-820b-a89b9ba6e7d2",
        "decision": ("Owner 2026-11-17T00:22Z: duckdb-direct; both CSV sources stale; "
                     "runner CSV path pre-ADR legacy; CSV refresh is fallback-only"),
        "snapshot": market.provenance,
        "frozen_csv": ({"path": market.csv_path_used,
                        "sha256": market.csv_sha256,
                        "role": ("pre-duckdb history only (frozen git-tracked file, NOT "
                                 "refreshed -- card note 4); IS-window loads stay "
                                 "byte-identical to prior cycles")}
                       if market.csv_sha256 else None),
        "seam_check": market.seam_check,
        "csv_fallback": ({"justification": args.csv_justification}
                         if args.bars_source == "csv" else None),
        "admission": admission,
    }
    holes = {
        "disclosure": ("sequence-aware citation (card ddc7e36f note 3): known feed "
                       "holes are reported, not papered over; the gap_ledger drain "
                       "(card 8a13ef0c) is pending -- OOS metrics carry these holes"),
        "oos_gap_ledger_open": admission["OOS"]["known_holes_cited"],
        "oos_unexpected_gaps": admission["OOS"]["unexpected_gaps"],
    }
    if full_window:
        # FULL-WINDOW DISCLOSURE: the truncation disclosure is REPLACED by a
        # full-window statement -- nothing was dropped, the whole window walked.
        bar_budget = {
            "cap_per_cell": None,
            "policy": ("FULL WINDOW: every bar of each window is walked; NO bar cap "
                       "is applied and no bar of the window is dropped (the "
                       "full_window experiment override, card aa278334)"),
            "windows": {w: {**window_bars[f"meta_{w}"],
                            "bars_dropped": window_bars[f"meta_{w}"]["bars_available_in_window"]
                                            - window_bars[f"meta_{w}"]["bars_used"],
                            "fraction_of_window_walked": round(
                                window_bars[f"meta_{w}"]["bars_used"]
                                / window_bars[f"meta_{w}"]["bars_available_in_window"], 4)}
                        for w in WINDOWS},
            "disclosure": ("FULL-WINDOW: the IS window holds "
                           f"{window_bars['meta_IS']['bars_available_in_window']:,} M15 bars and the OOS "
                           f"window {window_bars['meta_OOS']['bars_available_in_window']:,}; ALL of each "
                           "were walked (no bar cap), so every IS/OOS metric here covers "
                           "the full window."),
        }
    else:
        bar_budget = {
            "cap_per_cell": cap,
            "policy": ("only the most recent `cap` bars of each window are walked (the holdout "
                       "end is kept); the remainder of the window is NOT walked and is not "
                       "represented in any metric below"),
            "windows": {w: {**window_bars[f"meta_{w}"],
                            "bars_dropped": window_bars[f"meta_{w}"]["bars_available_in_window"]
                                            - window_bars[f"meta_{w}"]["bars_used"],
                            "fraction_of_window_walked": round(
                                window_bars[f"meta_{w}"]["bars_used"]
                                / window_bars[f"meta_{w}"]["bars_available_in_window"], 4)}
                        for w in WINDOWS},
            "disclosure": ("TRUNCATION: the IS window holds "
                           f"{window_bars['meta_IS']['bars_available_in_window']:,} M15 bars and the OOS "
                           f"window {window_bars['meta_OOS']['bars_available_in_window']:,}; only the most "
                           f"recent {cap:,} of each were walked, so every IS/OOS metric here covers "
                           f"{cap:,} bars, not the full window."),
        }
    review = {
        "schema": "rsi_cycle_review_v2", "cycle_id": cycle_id,
        "cycle_id_source": cycle_id_source,
        "card": "4864096b-2c8a-4d1f-81f9-46b203be33f6",
        "data_source_card": "ddc7e36f-a677-46d0-820b-a89b9ba6e7d2",
        "stage": "B", "autonomy_level": "(a) proposals-only", "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbol": SYMBOL, "timeframes": ["M15"], "bar_cap_per_cell": cap,
        "full_window": full_window,
        "full_window_admission": full_window_admission,
        "cost_model": {"name": "Liora FTMO table via tournament.harness.cost_model_for('XAUUSD')",
                       "applied_to_all_trades": True},
        "rr_floor": floor_anchor,
        "expected_move_definition": MFE_DEFINITION,
        "bar_budget": bar_budget,
        "factor_independence": independence,
        "gate_attribution": gate_attribution,
        "cells": {k: {kk: vv for kk, vv in v.items()} for k, v in cells.items()},
        "proposals": proposals,
        "cycle_findings": {
            "inert_parameter_guard_fails": inert_hits,
            "zero_signal_lanes": zero_lanes,
            "zero_signal_waiver": (
                "--allow-zero-signals (explicitly waived; zero-signal lanes "
                "recorded, cycle NOT failed)" if (zero_lanes and args.allow_zero_signals)
                else None),
            "loud_fail": bool(inert_hits) or bool(zero_lanes and not args.allow_zero_signals),
            "holdout_data_holes": holes,
        },
        "data_source": data_source,
    }
    out = REPO_ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write (card 27bd5fcc): a concurrent reader must never observe a
    # truncated review document.  Fail-loud: I/O errors propagate.
    _atomic_write_text(out, json.dumps(review, indent=2) + "\n")
    market.close()
    print(f"[done] wrote {out} proposals={len(proposals)} inert_fails={len(inert_hits)}")
    # I-14 zero-signal guard: a cell that produced NO signals fails the cycle
    # LOUDLY (non-zero exit) -- the review JSON is still written above so the
    # finding is auditable.  --allow-zero-signals waives it explicitly.
    if zero_lanes and not args.allow_zero_signals:
        print(f"[guard] ZERO-SIGNAL LANES (I-14): {len(zero_lanes)} cell(s) "
              f"produced no signals: {', '.join(zero_lanes)}", flush=True)
        print("[guard] FAILING LOUD: zero-signal lanes (pass --allow-zero-signals "
              "to waive explicitly)", flush=True)
        return 3
    if zero_lanes:
        print(f"[guard] zero-signal lanes WAIVED (--allow-zero-signals): "
              f"{', '.join(zero_lanes)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
