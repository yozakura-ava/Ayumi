#!/usr/bin/env python3
"""Research-account ingest — staged/mock cTrader configs -> DuckDB bars+fills store.

Card 0edac594-cfd8-481f-bf5e-2b4e5d079f14 (sprint 2026-11-26-ava-ftmo-dreaming
P4-C1, parent 80ac15ad).

MOCK-ONLY RE-SCOPE (structural, not advisory)
---------------------------------------------
This phase builds against staged/mock inputs ONLY: the owner's three surface
items were unanswered at dispatch, so no live or demo cTrader endpoint may be
touched. The refusal is STRUCTURAL — this module contains no network client
code at all, and additionally any staged config whose ``endpoint`` field does
not declare an explicit ``mock://`` / ``staged://`` endpoint raises
:class:`MockOnlyRescopeError` BEFORE any ingest work happens. No silent
fallback exists; a config that also carries a ``host`` field is refused the
same way (staged fixtures declare mock endpoints, never connection hosts).

What lands where
----------------
``--bars`` staged doc (``research_bars_staged_v1``) -> ``research_bars`` table
``--fills`` staged doc (``research_fills_staged_v1``) -> ``research_fills`` table

Both tables carry ``account_id`` on every row; the account id comes from the
REQUIRED ``--account-id`` CLI parameter — there is NO default, so no invented
sample account directory is ever committed. Store conventions mirror
``src/forex_bot/factory/storage.py`` (FactoryVerdictStore): caller-supplied
``db_path`` (pytest ``tmp_path`` in tests — never a fixed repo data location),
idempotent ``CREATE TABLE IF NOT EXISTS`` schema + additive version table,
typed columns, ISO-8601 strings for domain timestamps, and deterministic
natural keys so re-ingesting the same staged file is an idempotent
``INSERT OR REPLACE`` (one row per bar/fill, proven by test).

Exit codes: 0 ok · 2 usage/input/validation (field named) · 4 mock-only
re-scope refusal.

CLI:
    python3 scripts/factory/research_account_ingest.py \
        --account-id <research-account-id> \
        --store <path/to/research-account.duckdb> \
        [--bars <staged-bars.yaml|json>] [--fills <staged-fills.yaml|json>]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]  # scripts/factory/ -> repo root
for _p in (REPO_ROOT / "src", REPO_ROOT / "src" / "forex_bot"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import duckdb

BARS_SCHEMA = "research_bars_staged_v1"
FILLS_SCHEMA = "research_fills_staged_v1"
STORE_SCHEMA_VERSION = 1

# The ONLY endpoint declarations a staged config may carry (mock-only re-scope).
MOCK_ENDPOINT_PREFIXES = ("mock://", "staged://")

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_MOCK_ONLY = 4

_BAR_REQUIRED = ("symbol", "timeframe", "ts", "open", "high", "low", "close")
_FILL_REQUIRED = ("fill_id", "strategy_id", "symbol", "side", "qty", "price", "ts")
_TIMEFRAME_RE = re.compile(r"^M(\d+)$")  # deploy_roster.py convention: M<int>


class MockOnlyRescopeError(RuntimeError):
    """A staged config named a live/demo endpoint — mock-only re-scope refusal."""


# ---------------------------------------------------------------------------
# staged-config loading + loud validation (field named, never silent partial)
# ---------------------------------------------------------------------------


def _read_text(path: Path, kind: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"staged {kind} config unreadable ({path}): {exc}") from exc


def _parse_doc(raw: str, path: Path, kind: str) -> dict:
    if path.suffix.lower() == ".json":
        try:
            doc: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"staged {kind} config is not valid JSON ({path}): {exc}"
            ) from exc
    else:
        try:
            doc = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise ValueError(
                f"staged {kind} config is not valid YAML ({path}): {exc}"
            ) from exc
    if not isinstance(doc, dict):
        raise ValueError(
            f"staged {kind} config ({path}) must parse to a mapping/object, "
            f"got {type(doc).__name__}"
        )
    return doc


def load_staged_bars(path: str | Path) -> dict:
    """Load + schema-check a staged bars doc (yaml/json). Loud on any defect."""
    path = Path(path)
    doc = _parse_doc(_read_text(path, "bars"), path, "bars")
    if doc.get("schema") != BARS_SCHEMA:
        raise ValueError(
            f"staged bars config ({path}): field 'schema' must be "
            f"{BARS_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    return doc


def load_staged_fills(path: str | Path) -> dict:
    """Load + schema-check a staged fills doc (yaml/json). Loud on any defect."""
    path = Path(path)
    doc = _parse_doc(_read_text(path, "fills"), path, "fills")
    if doc.get("schema") != FILLS_SCHEMA:
        raise ValueError(
            f"staged fills config ({path}): field 'schema' must be "
            f"{FILLS_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    return doc


def enforce_mock_only_endpoint(doc: dict, path: Path, *, kind: str) -> None:
    """Refuse any staged config that does not declare an explicit mock endpoint.

    Runs BEFORE any ingest work. This module has no network client code at
    all; the check is the second layer of the structural mock-only guarantee:
    a config that names a live/demo endpoint is rejected here instead of
    being treated as something a later phase could 'just connect to'.
    """
    endpoint = doc.get("endpoint")
    if endpoint is None:
        raise ValueError(
            f"staged {kind} config ({path}): missing required field 'endpoint' "
            "(mock-only re-scope: declare an explicit mock:// or staged:// endpoint)"
        )
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError(
            f"staged {kind} config ({path}): field 'endpoint' must be a non-empty string"
        )
    if not endpoint.startswith(MOCK_ENDPOINT_PREFIXES):
        raise MockOnlyRescopeError(
            f"MOCK-ONLY RE-SCOPE VIOLATION: staged {kind} config ({path}) declares "
            f"endpoint {endpoint!r} — this card builds against staged/mock inputs "
            "ONLY; live/demo endpoints (ws://, wss://, https://, raw broker hosts) "
            "are refused before any socket opens. Re-stage with a mock:// or "
            "staged:// endpoint."
        )
    if "host" in doc:
        raise MockOnlyRescopeError(
            f"MOCK-ONLY RE-SCOPE VIOLATION: staged {kind} config ({path}) carries a "
            f"'host' field ({doc['host']!r}) — staged fixtures declare mock:// / "
            "staged:// endpoints only, never connection hosts."
        )


# ---------------------------------------------------------------------------
# row validation -> deterministic store rows
# ---------------------------------------------------------------------------


def _require_account_id(account_id: Any) -> str:
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError(
            "account_id must be a non-empty string (no default exists — "
            "pass --account-id; no sample account is invented)"
        )
    return account_id.strip()


def _number(value: Any, field: str, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{where}: field '{field}' must be a number, got {type(value).__name__}"
        )
    return float(value)


def _ts(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"{where}: field 'ts' must be a non-empty ISO-8601 string"
        )
    return value.strip()


def _bar_row(bar: Any, index: int, path: Path, account_id: str) -> tuple:
    where = f"staged bars config ({path}) bars[{index}]"
    if not isinstance(bar, dict):
        raise ValueError(f"{where} must be a mapping, got {type(bar).__name__}")
    for key in _BAR_REQUIRED:
        if bar.get(key) is None:
            raise ValueError(f"{where}: missing required field '{key}'")
    symbol = bar["symbol"]
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"{where}: field 'symbol' must be a non-empty string")
    symbol = symbol.strip().upper()
    tf = bar["timeframe"]
    m = _TIMEFRAME_RE.match(tf.strip().upper()) if isinstance(tf, str) else None
    if not m or int(m.group(1)) <= 0:
        raise ValueError(f"{where}: field 'timeframe' {tf!r} is not M<positive int>")
    timeframe = m.group(0).upper()
    ts = _ts(bar["ts"], where)
    o = _number(bar["open"], "open", where)
    h = _number(bar["high"], "high", where)
    low = _number(bar["low"], "low", where)
    c = _number(bar["close"], "close", where)
    volume = bar.get("volume")
    vol = None if volume is None else _number(volume, "volume", where)
    bar_id = f"{account_id}|{symbol}|{timeframe}|{ts}"
    return (bar_id, account_id, symbol, timeframe, ts, o, h, low, c, vol)


def _bars_rows(doc: dict, path: Path, account_id: str) -> list[tuple]:
    bars = doc.get("bars")
    if bars is None:
        raise ValueError(
            f"staged bars config ({path}): missing required field 'bars'"
        )
    if not isinstance(bars, list):
        raise ValueError(
            f"staged bars config ({path}): field 'bars' must be a list, "
            f"got {type(bars).__name__}"
        )
    rows: list[tuple] = []
    seen: set[str] = set()
    for i, bar in enumerate(bars):
        row = _bar_row(bar, i, path, account_id)
        if row[0] in seen:
            raise ValueError(
                f"staged bars config ({path}): duplicate bar (account_id, symbol, "
                f"timeframe, ts) at bars[{i}] — {row[0]!r}"
            )
        seen.add(row[0])
        rows.append(row)
    return rows


def _fill_row(fill: Any, index: int, path: Path, account_id: str) -> tuple:
    where = f"staged fills config ({path}) fills[{index}]"
    if not isinstance(fill, dict):
        raise ValueError(f"{where} must be a mapping, got {type(fill).__name__}")
    for key in _FILL_REQUIRED:
        if fill.get(key) is None:
            raise ValueError(f"{where}: missing required field '{key}'")
    fill_id = fill["fill_id"]
    if not isinstance(fill_id, str) or not fill_id.strip():
        raise ValueError(f"{where}: field 'fill_id' must be a non-empty string")
    strategy_id = fill["strategy_id"]
    if not isinstance(strategy_id, str) or not strategy_id.strip():
        raise ValueError(f"{where}: field 'strategy_id' must be a non-empty string")
    symbol = fill["symbol"]
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"{where}: field 'symbol' must be a non-empty string")
    symbol = symbol.strip().upper()
    side = fill["side"]
    if not isinstance(side, str) or side.strip().lower() not in ("buy", "sell"):
        raise ValueError(
            f"{where}: field 'side' {side!r} must be 'buy' or 'sell'"
        )
    qty = _number(fill["qty"], "qty", where)
    if qty <= 0:
        raise ValueError(f"{where}: field 'qty' must be > 0")
    price = _number(fill["price"], "price", where)
    if price <= 0:
        raise ValueError(f"{where}: field 'price' must be > 0")
    ts = _ts(fill["ts"], where)
    pnl = fill.get("pnl")
    realized = None if pnl is None else _number(pnl, "pnl", where)
    return (
        fill_id.strip(),
        account_id,
        strategy_id.strip(),
        symbol,
        side.strip().lower(),
        qty,
        price,
        realized,
        ts,
    )


def _fills_rows(doc: dict, path: Path, account_id: str) -> list[tuple]:
    fills = doc.get("fills")
    if fills is None:
        raise ValueError(
            f"staged fills config ({path}): missing required field 'fills'"
        )
    if not isinstance(fills, list):
        raise ValueError(
            f"staged fills config ({path}): field 'fills' must be a list, "
            f"got {type(fills).__name__}"
        )
    rows: list[tuple] = []
    seen: set[str] = set()
    for i, fill in enumerate(fills):
        row = _fill_row(fill, i, path, account_id)
        if row[0] in seen:
            raise ValueError(
                f"staged fills config ({path}): duplicate fill_id {row[0]!r} "
                f"at fills[{i}]"
            )
        seen.add(row[0])
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# store (FactoryVerdictStore conventions: caller-supplied path, idempotent
# schema, per-call connections, INSERT OR REPLACE natural keys)
# ---------------------------------------------------------------------------

_RESEARCH_BARS_DDL = """
CREATE TABLE IF NOT EXISTS research_bars (
    bar_id     VARCHAR PRIMARY KEY,
    account_id VARCHAR NOT NULL,
    symbol     VARCHAR NOT NULL,
    timeframe  VARCHAR NOT NULL,
    ts         VARCHAR NOT NULL,
    "open"     DOUBLE NOT NULL,
    high       DOUBLE NOT NULL,
    low        DOUBLE NOT NULL,
    close      DOUBLE NOT NULL,
    volume     DOUBLE,
    created_at TIMESTAMPTZ DEFAULT now()
)
"""

_RESEARCH_FILLS_DDL = """
CREATE TABLE IF NOT EXISTS research_fills (
    fill_id     VARCHAR PRIMARY KEY,
    account_id  VARCHAR NOT NULL,
    strategy_id VARCHAR NOT NULL,
    symbol      VARCHAR NOT NULL,
    side        VARCHAR NOT NULL,
    qty         DOUBLE NOT NULL,
    price       DOUBLE NOT NULL,
    pnl         DOUBLE,
    ts          VARCHAR NOT NULL,
    created_at  TIMESTAMPTZ DEFAULT now()
)
"""

_RESEARCH_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS _research_account_schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ DEFAULT now()
)
"""

_BAR_INSERT = """
INSERT OR REPLACE INTO research_bars
    (bar_id, account_id, symbol, timeframe, ts, "open", high, low, close, volume)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_FILL_INSERT = """
INSERT OR REPLACE INTO research_fills
    (fill_id, account_id, strategy_id, symbol, side, qty, price, pnl, ts)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class ResearchAccountStore:
    """DuckDB bars+fills store for research accounts (mock-only phase).

    Mirrors FactoryVerdictStore conventions: caller-supplied ``db_path``
    (never a fixed repo data location — pytest ``tmp_path`` in tests),
    idempotent :meth:`ensure_schema`, one short-lived connection per call,
    deterministic natural keys for idempotent re-ingest. Both ingest
    entrypoints re-run the mock-only endpoint enforcement so no code path
    can land live-endpoint-staged rows in the store.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    # ── schema management ───────────────────────────────────────────────

    def ensure_schema(self) -> None:
        """Create the tables + version row (idempotent — safe to re-run)."""
        with duckdb.connect(str(self.db_path)) as conn:
            conn.execute(_RESEARCH_BARS_DDL)
            conn.execute(_RESEARCH_FILLS_DDL)
            conn.execute(_RESEARCH_VERSION_DDL)
            cur = conn.execute(
                "SELECT MAX(version) FROM _research_account_schema_version"
            ).fetchone()
            current = cur[0] if cur and cur[0] is not None else 0
            if current < STORE_SCHEMA_VERSION:
                conn.execute(
                    "INSERT INTO _research_account_schema_version (version) "
                    "VALUES (?)",
                    [STORE_SCHEMA_VERSION],
                )

    # ── write (mock-only enforced before any row lands) ─────────────────

    def ingest_bars(self, doc: dict, path: Path, *, account_id: str) -> int:
        """Validate + upsert staged bars rows. Returns the row count written."""
        account_id = _require_account_id(account_id)
        enforce_mock_only_endpoint(doc, Path(path), kind="bars")
        rows = _bars_rows(doc, Path(path), account_id)
        if not rows:
            return 0
        self.ensure_schema()
        with duckdb.connect(str(self.db_path)) as conn:
            conn.executemany(_BAR_INSERT, rows)
        return len(rows)

    def ingest_fills(self, doc: dict, path: Path, *, account_id: str) -> int:
        """Validate + upsert staged fills rows. Returns the row count written."""
        account_id = _require_account_id(account_id)
        enforce_mock_only_endpoint(doc, Path(path), kind="fills")
        rows = _fills_rows(doc, Path(path), account_id)
        if not rows:
            return 0
        self.ensure_schema()
        with duckdb.connect(str(self.db_path)) as conn:
            conn.executemany(_FILL_INSERT, rows)
        return len(rows)

    # ── read (CLI + report + tests) ─────────────────────────────────────

    def fetch_bars(self, *, account_id: str | None = None) -> list[dict]:
        self.ensure_schema()
        with duckdb.connect(str(self.db_path), read_only=True) as conn:
            if account_id is None:
                rows = conn.execute(
                    'SELECT bar_id, account_id, symbol, timeframe, ts, "open", '
                    "high, low, close, volume FROM research_bars "
                    "ORDER BY ts, symbol, timeframe"
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT bar_id, account_id, symbol, timeframe, ts, "open", '
                    "high, low, close, volume FROM research_bars "
                    "WHERE account_id = ? ORDER BY ts, symbol, timeframe",
                    [account_id],
                ).fetchall()
            cols = [d[0] for d in conn.description]
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def fetch_fills(
        self,
        *,
        account_id: str | None = None,
        strategy_id: str | None = None,
    ) -> list[dict]:
        self.ensure_schema()
        where = ["WHERE 1=1"]
        params: list[str] = []
        if account_id is not None:
            where.append("AND account_id = ?")
            params.append(account_id)
        if strategy_id is not None:
            where.append("AND strategy_id = ?")
            params.append(strategy_id)
        with duckdb.connect(str(self.db_path), read_only=True) as conn:
            rows = conn.execute(
                "SELECT fill_id, account_id, strategy_id, symbol, side, qty, "
                "price, pnl, ts FROM research_fills "
                f"{' '.join(where)} ORDER BY ts, strategy_id, fill_id",
                params,
            ).fetchall()
            cols = [d[0] for d in conn.description]
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def stats(self, *, account_id: str | None = None) -> dict:
        """Aggregate summary (accounts, bar census, fill census, strategies)."""
        self.ensure_schema()
        where = "" if account_id is None else "WHERE account_id = ?"
        params = [] if account_id is None else [account_id]
        with duckdb.connect(str(self.db_path), read_only=True) as conn:
            bars_by_symbol = {
                r[0]: int(r[1])
                for r in conn.execute(
                    f"SELECT symbol, COUNT(*) FROM research_bars {where} "
                    "GROUP BY symbol ORDER BY symbol",
                    params,
                ).fetchall()
            }
            fills_total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM research_fills {where}", params
                ).fetchone()[0]
            )
            strategies = [
                r[0]
                for r in conn.execute(
                    f"SELECT DISTINCT strategy_id FROM research_fills {where} "
                    "ORDER BY strategy_id",
                    params,
                ).fetchall()
            ]
            accounts = sorted(
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT account_id FROM research_bars "
                    "UNION SELECT DISTINCT account_id FROM research_fills"
                ).fetchall()
            )
        return {
            "accounts": accounts,
            "bars_total": sum(bars_by_symbol.values()),
            "bars_by_symbol": bars_by_symbol,
            "fills_total": fills_total,
            "strategies": strategies,
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="research_account_ingest",
        description=(
            "Ingest staged/mock research-account bars+fills into a DuckDB "
            "store (mock-only re-scope — no network client exists in this "
            "module; live/demo endpoints are refused before any socket opens)."
        ),
    )
    parser.add_argument(
        "--account-id",
        required=True,
        help="Research account id (REQUIRED — no default, nothing invented).",
    )
    parser.add_argument(
        "--store",
        required=True,
        type=Path,
        help="DuckDB store path (caller-supplied; tests use tmp_path).",
    )
    parser.add_argument(
        "--bars",
        type=Path,
        default=None,
        help=f"Staged bars config ({BARS_SCHEMA}, yaml or json).",
    )
    parser.add_argument(
        "--fills",
        type=Path,
        default=None,
        help=f"Staged fills config ({FILLS_SCHEMA}, yaml or json).",
    )
    args = parser.parse_args(argv)

    if args.bars is None and args.fills is None:
        print(
            "RESEARCH_INGEST REJECT: nothing to ingest — pass --bars and/or --fills",
            file=sys.stderr,
        )
        return EXIT_INPUT

    store = ResearchAccountStore(args.store)
    written_bars = 0
    written_fills = 0
    try:
        account_id = _require_account_id(args.account_id)
        if args.bars is not None:
            doc = load_staged_bars(args.bars)
            written_bars = store.ingest_bars(doc, args.bars, account_id=account_id)
        if args.fills is not None:
            doc = load_staged_fills(args.fills)
            written_fills = store.ingest_fills(
                doc, args.fills, account_id=account_id
            )
    except MockOnlyRescopeError as exc:
        print(f"RESEARCH_INGEST MOCK-ONLY RE-SCOPE REFUSAL: {exc}", file=sys.stderr)
        return EXIT_MOCK_ONLY
    except ValueError as exc:
        print(f"RESEARCH_INGEST REJECT: {exc}", file=sys.stderr)
        return EXIT_INPUT

    print(
        f"research ingest ok: account={account_id} bars={written_bars} "
        f"fills={written_fills} store={store.db_path}"
    )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
