"""Warmup seeding from the ayumi_market snapshot (card 032fd09e).

Broker-mode cold starts build every bar from live ticks only — with
``min_bars_for_evaluation=50`` on M5 that parks strategy evaluation for
4-5h after every restart. This module seeds each roster symbol x required
timeframe from the ``ayumi_market.duckdb`` snapshot so evaluation resumes
immediately, WITHOUT a broker/network session (RULE #1): the store is
copied to a /tmp temp file and read read-only; the live store file is
never opened in place.

Safety contract:

- env gate ``AYUMI_WARMUP_SEED``: unset/empty or explicit falsy -> exact
  current behavior (zero reads, zero logs); unparseable -> loud ERROR and
  live-warmup fallback.
- snapshot staleness: the seed's last completed bar must sit at the most
  recent bar slot the venue SHOULD have closed (schedule-aware: holiday
  calendar + weekend from the shared ``market_hours`` module, plus the
  symbol's session break; card cbdfbcad), with tolerance of one interval.
  A genuine mid-week gap still fails closed. Any parity failure -> loud
  ERROR, honest abort seeding, ``engine._bars`` untouched.
- splice hygiene: bars at/after the current period start are dropped (the
  forming period belongs to live); duplicates collapse by timestamp; bars
  are handed to the existing ``ForwardTestEngine.preload_bars`` so the
  live bar builder appends onto a contiguous tail.

The snapshot reader is the duckdb provider seam. A broker-IPC trendbars
provider can slot in beside it later without touching the engine (the
engine only ever calls :func:`try_seed_engine`).
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping, Sequence

from backtest.engine import Bar
from storage.market_duckdb_writer import timeframe_label

from . import market_hours
from .market_hours import is_slot_closed

logger = logging.getLogger("ayumi.warmup_seed")

#: Gate env var. Production sets ``AYUMI_WARMUP_SEED=1`` (systemd env or
#: launcher); unset keeps byte-identical legacy behavior.
ENV_GATE = "AYUMI_WARMUP_SEED"

#: Canonical store location (card 032fd09e). Override per-call in tests;
#: never point a TEST at the real store. Derived from the home dir — the
#: fresh-history import sanitized the literal path into a ``<user>``
#: placeholder that broke the default at runtime.
DEFAULT_SNAPSHOT_PATH = str(Path.home() / "projects" / "Ayumi" / "data" / "ayumi_market.duckdb")

_GATE_ENABLE = {"1", "true", "yes", "on"}
_GATE_DISABLE = {"0", "false", "no", "off", ""}

# cTrader's XAUUSD schedule has a daily one-hour break.  Keep this calendar
# local to the seed parity check: it is deliberately not a global tolerance,
# because a quiet period on one symbol must not hide a stale feed on another.
# Values are seconds from midnight UTC, with the end boundary excluded.
_SYMBOL_SESSION_BREAKS_UTC: dict[str, tuple[tuple[int, int], ...]] = {
    "XAUUSD": ((21 * 60 * 60, 22 * 60 * 60),),
}


class ParityError(Exception):
    """Seed data fails the startup freshness/parity assertion."""


class SnapshotReadError(Exception):
    """The snapshot could not be copied/read (missing file, bad schema...)."""


@dataclass(frozen=True)
class SeedPrep:
    """Validated seed rows for one symbol/timeframe key."""

    rows: list[tuple[int, float, float, float, float, float]]  # (ts, o, h, l, c, v)
    deduped: int
    dropped_forming: int
    last_ts: int


def read_snapshot_bars(
    db_path: str,
    symbols: Sequence[str],
    timeframe_labels: Sequence[str],
) -> dict[tuple[str, str], list[tuple[int, float, float, float, float, float]]]:
    """Copy-then-read the bars table: newest-last, filtered by symbol+tf.

    The live store is NEVER opened in place — ``db_path`` is copied to a
    /tmp temp file first and the copy is opened ``read_only=True``. The
    temp file is removed even on failure.
    """
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="ayumi-warmup-", suffix=".duckdb", dir="/tmp")
        os.close(fd)
        shutil.copy2(db_path, tmp_path)
        wal_src = db_path + '.wal'
        if os.path.exists(wal_src):
            # WAL-pending rows since the last checkpoint (writer crash/OOM = no
            # clean-close checkpoint) must ride along; duckdb replays the copy's
            # WAL on open (verified: duckdb 2.0.0, read_only=True).
            shutil.copy2(wal_src, tmp_path + '.wal')
        import duckdb

        con = duckdb.connect(tmp_path, read_only=True)
        try:
            tf_ph = ", ".join("?" for _ in timeframe_labels)
            sym_ph = ", ".join("?" for _ in symbols)
            sql = (
                "SELECT symbol, timeframe, timestamp_utc, open, high, low, close, volume "
                f"FROM bars WHERE timeframe IN ({tf_ph}) AND symbol IN ({sym_ph}) "
                "ORDER BY timestamp_utc ASC"
            )
            rows = con.execute(sql, [*timeframe_labels, *symbols]).fetchall()
        finally:
            con.close()
    except Exception as exc:
        raise SnapshotReadError(
            f"could not read warmup snapshot {db_path!r}: {exc}"
        ) from exc
    finally:
        if tmp_path is not None:
            for tmp_artifact in (tmp_path, tmp_path + '.wal'):
                try:
                    os.unlink(tmp_artifact)
                except OSError:
                    pass

    out: dict[tuple[str, str], list[tuple[int, float, float, float, float, float]]] = {}
    for sym, tf, ts, o, h, low, c, v in rows:
        out.setdefault((sym, tf), []).append(
            (int(ts), float(o), float(h), float(low), float(c), float(v))
        )
    return out


def prepare_seed_rows(
    rows: Sequence[tuple[int, float, float, float, float, float]],
    period_minutes: int,
    now: datetime,
    symbol: str | None = None,
) -> SeedPrep:
    """Dedupe, drop the forming period, and assert startup parity.

    Parity: after dropping bars at/after the current period start, the last
    remaining bar must sit within one interval of the most recent bar slot
    the venue SHOULD have closed — computed schedule-aware by walking back
    over holiday/weekend closures and the symbol's session break
    (:func:`_schedule_expected_last`, card cbdfbcad).  A gap between OPEN
    slots beyond that one-interval tolerance raises :class:`ParityError`.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware UTC")
    interval = period_minutes * 60
    period_start = int(now.timestamp()) // interval * interval

    ordered = sorted(rows, key=lambda r: r[0])
    by_ts: dict[int, tuple[int, float, float, float, float, float]] = {}
    for row in ordered:
        by_ts[row[0]] = row  # keep-last == store upsert semantics
    deduped = len(ordered) - len(by_ts)

    kept: list[tuple[int, float, float, float, float, float]] = []
    dropped_forming = 0
    for row in sorted(by_ts.values(), key=lambda r: r[0]):
        if row[0] >= period_start:
            dropped_forming += 1
            continue
        if row[0] % interval != 0:
            raise ParityError(
                f"misaligned bar timestamp {row[0]} for interval {interval}s"
            )
        kept.append(row)

    if not kept:
        raise ParityError(
            f"no completed bars left after dropping {dropped_forming} forming-period bar(s)"
        )
    last_ts = kept[-1][0]
    expected_last = _schedule_expected_last(
        period_start, interval, symbol=symbol
    )
    gap = abs(last_ts - expected_last)
    tolerance = interval + _session_break_allowance(
        symbol, last_ts=last_ts, expected_last=expected_last
    )
    if gap > tolerance and _gap_crosses_closure(last_ts, expected_last):
        # Seam crossing (card cbdfbcad): every missing slot's window overlaps
        # a market closure — the snapshot legitimately ends at the previous
        # close (it cannot contain re-open bars it never checkpointed).
        # Seed across the seam using the last available bars.
        logger.info(
            "[warmup-seed] %s: gap %ds spans a market closure — seeding "
            "across the seam (last available bars)",
            symbol or "symbol?",
            gap,
        )
        gap = 0
    if gap > tolerance:
        last_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc).isoformat()
        exp_dt = datetime.fromtimestamp(expected_last, tz=timezone.utc).isoformat()
        raise ParityError(
            f"seed_last_ts={last_dt} but expected {exp_dt} "
            f"(gap={gap}s > tolerance {tolerance}s)"
        )
    return SeedPrep(rows=kept, deduped=deduped, dropped_forming=dropped_forming, last_ts=last_ts)


_MAX_SEAM_WALK_SLOTS = 5 * 24 * 60  # 1-minute-slot bound; ~5 days


def _gap_crosses_closure(last_ts: int, expected_last: int) -> bool:
    """True when (last_ts, expected_last] overlaps a market closure.

    Weekend: shared ``market_hours.is_forex_market_closed`` sampled hourly
    across the gap (weekend boundaries are hour-aligned on UTC constants).
    Holidays: any UTC date in the span present in the shared calendar.
    A genuine mid-week hole never overlaps a closure and still aborts.
    """
    start, end = sorted((last_ts, expected_last))
    start_dt = datetime.fromtimestamp(start, tz=timezone.utc)
    end_dt = datetime.fromtimestamp(end, tz=timezone.utc)
    dates = set()
    day = start_dt.date()
    while day <= end_dt.date():
        dates.add(day.isoformat())
        day += timedelta(days=1)
    if dates & set(market_hours.holiday_closures()):
        return True
    probe = start_dt
    while probe <= end_dt:
        if market_hours.is_forex_market_closed(probe):
            return True
        probe += timedelta(hours=1)
    return False


def _schedule_expected_last(
    period_start: int,
    interval: int,
    *,
    symbol: str | None = None,
    max_walk_slots: int | None = None,
) -> int:
    """Most recent completed bar slot the venue SHOULD have closed (card cbdfbcad).

    Walks bar slots back from ``period_start - interval`` while the slot sits
    inside a closure: full-day holiday calendar or forex weekend (shared
    ``market_hours.is_slot_closed`` — the SAME source the market-hours cards
    82447cf3/3ba17325 use; no second calendar) plus this module's per-symbol
    intra-day session break table. A bounded walk (default ~5 days of 1-minute
    slots) fails safe: exhausting it returns the naive wall-clock slot, which
    then fails parity loudly like before.
    """
    naive = period_start - interval
    limit = max_walk_slots if max_walk_slots is not None else _MAX_SEAM_WALK_SLOTS
    slot = naive
    for _ in range(limit + 1):
        if not is_slot_closed(slot):
            return slot
        slot -= interval
    return naive


def _session_break_allowance(
    symbol: str | None,
    *,
    last_ts: int,
    expected_last: int,
) -> int:
    """Return extra parity tolerance when the parity gap overlaps a break.

    Unchanged from the pre-seam contract (card 032fd09e): intra-day session
    breaks are a tolerance ALLOWANCE, not a hard no-bar window — the venue
    can print bars across a break. The seam walk above only covers full
    closures (weekend/holiday). The allowance is only active when the gap
    interval and the expected tail are on the same UTC date; break endpoints
    are half-open.
    """
    if not symbol:
        return 0
    breaks = _SYMBOL_SESSION_BREAKS_UTC.get(symbol.upper(), ())
    if not breaks:
        return 0
    last_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc)
    expected_dt = datetime.fromtimestamp(expected_last, tz=timezone.utc)
    if last_dt.date() != expected_dt.date():
        return 0
    day_start = int(
        last_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    gap_start, gap_end = sorted((last_ts, expected_last))
    for start, end in breaks:
        break_start = day_start + start
        break_end = day_start + end
        if gap_start < break_end and gap_end > break_start:
            return end - start
    return 0


def try_seed_engine(
    engine,
    *,
    env: Mapping[str, str] | None = None,
    now: datetime | None = None,
    db_path: str = DEFAULT_SNAPSHOT_PATH,
) -> bool:
    """Seed ``engine._bars`` from the snapshot when the gate allows it.

    Returns True when seeding happened, False otherwise (gate unset/closed,
    unparseable, parity failure, or read failure) — in every False case the
    engine is left untouched and live warmup proceeds as before.
    """
    env_map = os.environ if env is None else env
    raw = env_map.get(ENV_GATE)
    if raw is None or raw == "":
        return False  # unset: exact current behavior — zero reads, zero logs
    mode = raw.strip().lower()
    if mode in _GATE_DISABLE:
        return False  # explicit falsy: same silence
    if mode not in _GATE_ENABLE:
        logger.error(
            "[warmup-seed] %s=%r is unparseable (expected one of %s) — "
            "falling back to live warmup",
            ENV_GATE,
            raw,
            sorted(_GATE_ENABLE),
        )
        return False
    try:
        return _seed_from_snapshot(engine, now=now, db_path=db_path)
    except Exception:
        logger.exception("[warmup-seed] unexpected seeding failure — falling back to live warmup")
        return False


def _seed_from_snapshot(engine, *, now: datetime | None, db_path: str) -> bool:
    now = now if now is not None else datetime.now(timezone.utc)
    config = engine._config
    symbols = list(config.symbols or [config.symbol])
    try:
        labels = {tf: timeframe_label(tf) for tf in sorted(engine._required_timeframes)}
    except ValueError as exc:
        logger.error("[warmup-seed] %s — falling back to live warmup", exc)
        return False

    try:
        snapshot = read_snapshot_bars(
            db_path, symbols=symbols, timeframe_labels=sorted(set(labels.values()))
        )
    except SnapshotReadError as exc:
        logger.error("[warmup-seed] %s — falling back to live warmup", exc)
        return False

    # Validate EVERY required key first: parity is all-or-nothing, so a
    # single stale/missing key aborts the whole seeding with zero mutation.
    preps: dict[str, SeedPrep] = {}
    for sym in symbols:
        for tf, label in sorted(labels.items()):
            key = engine._bar_key(sym, tf)
            try:
                preps[key] = prepare_seed_rows(
                    snapshot.get((sym, label), []),
                    period_minutes=tf,
                    now=now,
                    symbol=sym,
                )
            except ParityError as exc:
                logger.error(
                    "[warmup-seed] parity FAIL %s: %s — aborting warmup seeding, "
                    "self._bars untouched, falling back to live warmup",
                    key,
                    exc,
                )
                return False

    # All keys passed parity — commit via the existing preload surface.
    for sym in symbols:
        for tf, label in sorted(labels.items()):
            prep = preps[engine._bar_key(sym, tf)]
            bars = [
                Bar(
                    time=datetime.fromtimestamp(ts, tz=timezone.utc),
                    open=o,
                    high=h,
                    low=low,
                    close=c,
                    volume=v,
                )
                for ts, o, h, low, c, v in prep.rows
            ]
            engine.preload_bars(sym, tf, bars)
            last_dt = datetime.fromtimestamp(prep.last_ts, tz=timezone.utc)
            logger.info(
                "Seeded %d bars for %s %s (source=duckdb-snapshot, parity=ok, last_ts=%s)",
                len(prep.rows),
                sym,
                label,
                last_dt.isoformat(),
            )
    return True
