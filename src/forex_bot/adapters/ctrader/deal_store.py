"""Local append-only deal store (card 95fb2ff9).

Craig 2026-12-03: "We should have the history recorded locally ideally linked
to the appropriate trade so analysis can be done locally as much as possible."

Store format: append-only, schema-versioned JSONL, one file per account:

    data/deals/deals_<account>.jsonl   (one enriched deal row per line)
    data/deals/watermark_<account>.json ({"last_executed_ms": N, "deal_count": N})

JSONL over SQLite/DuckDB: rows are already broker JSON (the existing export
path), the write pattern is strictly append-only, volumes are tiny (~1.2k
deals/month across both accounts), and every existing Ayumi analysis tooling
already streams JSONL. A DB would add a dependency and a second schema to
maintain for no query benefit at this size.

Each stored row = the raw broker deal fields as exported today, plus:
    schema_version, account, symbol        (resolved; placeholders never trusted)
    link_status                            ("linked" | "unlinked")
    ledger                                 ({} or {cell_id, strategy, outcome_r,
                                            exit_reason, event} from the live
                                            ledger's latest row for position_id)

Linkage is recomputed at query time from the current ledger (closes land in
the ledger after the deals are ingested); the stored link fields are the
ingest-time snapshot. Positions with no ledger row at all are kept with
link_status="unlinked" — never dropped (4 such slot-A positions exist).

Position-level net (incl. swap) = sum over the position's closing deals of
(gross_profit + commission + swap) / 100, where close_position_detail carries
the money fields in CENTS (card research ayumi-statement-backfill-2026-12-04:
omitting swap overstated slot-A Nov P/L by 162.16 USD).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

# ``deal_store.py`` is commonly invoked as a module with only ``src`` on
# PYTHONPATH.  Bootstrap the repository's scripts tree exactly as the ops
# readers do; silently treating every correction as absent corrupts indexes.
_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPTS = str(_REPO_ROOT / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
try:
    from rsi_v2.exit_ledger import active_ledger_rows
except ImportError as exc:
    raise RuntimeError(
        "deal_store requires scripts/rsi_v2/exit_ledger.py; refusing to "
        "load ledger without correction semantics"
    ) from exc

SCHEMA_VERSION = 1

# Broker positions IPC can return SYMBOL_<id> placeholders (cards f6227.../
# a1407a58); symbol names are resolved from this catalog, cross-checked against
# the ledger's own symbol where a link exists (ledger wins on conflict).
SYMBOL_BY_ID = {
    1: "EURUSD",
    2: "GBPUSD",
    4: "USDJPY",
    41: "XAUUSD",
}
UNKNOWN_SYMBOL = "unknown"

LINKED = "linked"
UNLINKED = "unlinked"


def utc_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def load_ledger_index(ledger_path: str) -> Dict[str, List[dict]]:
    """position_id -> ledger rows (event order preserved)."""
    idx: Dict[str, List[dict]] = defaultdict(list)
    if not os.path.exists(ledger_path):
        return idx
    with open(ledger_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            pid = row.get("position_id")
            if pid:
                idx[str(pid)].append(row)
    for pid, rows in list(idx.items()):
        idx[pid] = list(active_ledger_rows(rows))
    return idx


def ledger_ref(rows: List[dict]) -> dict:
    """Compact reference from a position's ledger rows (latest close wins)."""
    rows = list(active_ledger_rows(rows))
    if not rows:
        return {}
    ref: dict = {
        "cell_id": rows[-1].get("cell_id"),
        "strategy": None,
        "event": rows[-1].get("event"),
        "exit_reason": rows[-1].get("exit_reason"),
        "outcome_r": rows[-1].get("outcome_r"),
    }
    cell = ref.get("cell_id") or ""
    if "@" in cell:
        name = cell.split("@", 1)[0].split("live:", 1)[-1]
        # drop roster/bucket marker, e.g. "dc-rsi-... [demo-roster]" -> "dc-rsi-..."
        ref["strategy"] = name.split("[", 1)[0].strip()
    return ref


def resolve_symbol(deal: dict, ledger_symbol: Optional[str]) -> str:
    if ledger_symbol and ledger_symbol != UNKNOWN_SYMBOL and not str(ledger_symbol).startswith("SYMBOL_"):
        return ledger_symbol
    return SYMBOL_BY_ID.get(deal.get("symbol_id"), UNKNOWN_SYMBOL)


def enrich_deal(deal: dict, account: int, ledger_rows: List[dict]) -> dict:
    row = dict(deal)
    row["schema_version"] = SCHEMA_VERSION
    row["account"] = account
    row["symbol"] = resolve_symbol(deal, (ledger_rows[-1].get("symbol") if ledger_rows else None))
    row["ledger"] = ledger_ref(ledger_rows)
    row["link_status"] = LINKED if ledger_rows else UNLINKED
    return row


def is_closing_deal(deal: dict) -> bool:
    return bool(deal.get("close_position_detail"))


def position_net(deals: Iterable[dict]) -> dict:
    """Position-level money summary. Money fields are in CENTS on closing deals."""
    gross = comm = swap = 0.0
    closed_volume = 0.0
    n_close = 0
    for d in deals:
        cpd = d.get("close_position_detail") or {}
        if not cpd:
            continue
        gross += cpd.get("gross_profit", 0) / 100.0
        comm += cpd.get("commission", 0) / 100.0
        swap += cpd.get("swap", 0) / 100.0
        closed_volume += cpd.get("closed_volume", 0) / 10_000_000.0
        n_close += 1
    return {
        "closing_deals": n_close,
        "gross_usd": round(gross, 2),
        "commission_usd": round(comm, 2),
        "swap_usd": round(swap, 2),
        "net_usd": round(gross + comm + swap, 2),
        "closed_volume_lots": round(closed_volume, 4),
    }


class DealStore:
    def __init__(self, data_dir: str, ledger_path: Optional[str] = None):
        self.data_dir = data_dir
        self.ledger_path = ledger_path

    def deals_path(self, account: int) -> str:
        return os.path.join(self.data_dir, f"deals_{account}.jsonl")

    def watermark_path(self, account: int) -> str:
        return os.path.join(self.data_dir, f"watermark_{account}.json")

    def load_deals(self, account: int) -> Dict[int, dict]:
        """deal_id -> stored row (streaming read)."""
        out: Dict[int, dict] = {}
        path = self.deals_path(account)
        if not os.path.exists(path):
            return out
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                out[int(row["deal_id"])] = row
        return out

    def get_watermark(self, account: int) -> int:
        path = self.watermark_path(account)
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("last_executed_ms", 0))

    def set_watermark(self, account: int, last_executed_ms: int, deal_count: int) -> None:
        tmp = self.watermark_path(account) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"last_executed_ms": last_executed_ms, "deal_count": deal_count}, fh)
        os.replace(tmp, self.watermark_path(account))

    def append_deals(self, account: int, deals: Iterable[dict]) -> int:
        """Idempotent upsert-by-append: dedupe on deal_id, append only new rows.

        Rows are enriched against the ledger snapshot at ingest time.
        Returns the number of newly appended rows.
        """
        existing = self.load_deals(account)
        ledger_idx = load_ledger_index(self.ledger_path) if self.ledger_path else {}
        os.makedirs(self.data_dir, exist_ok=True)
        new_rows: List[dict] = []
        for d in deals:
            did = int(d["deal_id"])
            if did in existing:
                continue
            pid = str(d.get("position_id", ""))
            lrows = ledger_idx.get(pid, [])
            row = enrich_deal(d, account, lrows)
            new_rows.append(row)
            existing[did] = row
        if not new_rows:
            return 0
        with open(self.deals_path(account), "a", encoding="utf-8") as fh:
            for row in sorted(new_rows, key=lambda r: r["created_ms"]):
                fh.write(json.dumps(row) + "\n")
        return len(new_rows)

    # ---- query surface -------------------------------------------------
    def rehydrated_deals(self, account: int) -> List[dict]:
        """Stored rows with link fields refreshed against the CURRENT ledger."""
        deals = sorted(self.load_deals(account).values(), key=lambda r: r["created_ms"])
        if not self.ledger_path:
            return deals
        ledger_idx = load_ledger_index(self.ledger_path)
        out = []
        for row in deals:
            lrows = ledger_idx.get(str(row.get("position_id")), [])
            fresh = dict(row)
            fresh["symbol"] = resolve_symbol(row, (lrows[-1].get("symbol") if lrows else None))
            fresh["ledger"] = ledger_ref(lrows)
            fresh["link_status"] = LINKED if lrows else UNLINKED
            out.append(fresh)
        return out

    def positions(self, account: int, since_ms: int = 0, link_status: Optional[str] = None) -> List[dict]:
        """Position-level summaries (net incl. swap), linked to ledger trades."""
        by_pos: Dict[Any, List[dict]] = defaultdict(list)
        for row in self.rehydrated_deals(account):
            if link_status and row.get("link_status") != link_status:
                continue
            by_pos[(account, row["position_id"])].append(row)
        out = []
        for (acct, pid), rows in sorted(by_pos.items(), key=lambda kv: str(kv[0])):
            if since_ms and min(r["created_ms"] for r in rows) < since_ms:
                continue  # filter on position FIRST deal, never partial money sums
            led = rows[0].get("ledger") or {}
            symbols = [r.get("symbol") for r in rows if r.get("symbol") not in (None, UNKNOWN_SYMBOL)]
            sym = symbols[0] if symbols else UNKNOWN_SYMBOL
            out.append({
                "account": acct,
                "position_id": str(pid),
                "symbol": sym,
                "link_status": rows[0].get("link_status"),
                "strategy": led.get("strategy"),
                "cell_id": led.get("cell_id"),
                "exit_reason": led.get("exit_reason"),
                "outcome_r": led.get("outcome_r"),
                "first_deal_ms": rows[0]["created_ms"],
                "day": day_str(rows[0]["created_ms"]),
                "deals": len(rows),
                **position_net(rows),
            })
        return out

    def group_report(self, account: int, group_by: str = "day", since_ms: int = 0) -> List[dict]:
        """Aggregate position net by day | symbol | strategy | account."""
        keyf = {
            "day": lambda p: p["day"],
            "symbol": lambda p: p["symbol"],
            "strategy": lambda p: p["strategy"] or UNLINKED,
            "account": lambda p: str(p["account"]),
        }[group_by]
        agg: Dict[Any, dict] = {}
        for p in self.positions(account, since_ms=since_ms):
            k = keyf(p)
            a = agg.setdefault(k, {"group": k, "positions": 0, "net_usd": 0.0,
                                   "gross_usd": 0.0, "swap_usd": 0.0, "unlinked": 0})
            a["positions"] += 1
            a["net_usd"] += p["net_usd"]
            a["gross_usd"] += p["gross_usd"]
            a["swap_usd"] += p["swap_usd"]
            a["unlinked"] += 1 if p["link_status"] == UNLINKED else 0
        for a in agg.values():
            for f in ("net_usd", "gross_usd", "swap_usd"):
                a[f] = round(a[f], 2)
        return sorted(agg.values(), key=lambda a: str(a["group"]))


def main(argv: Optional[List[str]] = None) -> int:
    """Read-only query CLI: local files only, never touches the broker.

    Usage:
        PYTHONPATH=src/forex_bot:src python -m forex_bot.adapters.ctrader.deal_store \
            --account 46877902 --group-by symbol [--since 2026-12-01T00:00:00Z] [--positions]
    """
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../.."))
    p = argparse.ArgumentParser(description="Query the local Ayumi deal store (no broker calls).")
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--data-dir", default=os.path.join(repo, "data", "deals"))
    p.add_argument("--ledger", default=os.path.join(repo, "data", "rsi_v2", "live", "tft_trade_v1.jsonl"))
    p.add_argument("--group-by", choices=["day", "symbol", "strategy", "account"], default="day")
    p.add_argument("--since", default=None, help="ISO-UTC; filters positions by first deal time")
    p.add_argument("--positions", action="store_true", help="print per-position rows instead of groups")
    p.add_argument("--unlinked-only", action="store_true")
    ns = p.parse_args(argv)
    since_ms = 0
    if ns.since:
        since_ms = int(datetime.strptime(ns.since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() * 1000)
    store = DealStore(ns.data_dir, ledger_path=ns.ledger)
    if ns.positions:
        for row in store.positions(ns.account, since_ms=since_ms,
                                   link_status=UNLINKED if ns.unlinked_only else None):
            print(json.dumps(row))
    else:
        for row in store.group_report(ns.account, group_by=ns.group_by, since_ms=since_ms):
            print(json.dumps(row))
    return 0


if __name__ == "__main__":
    sys.exit(main())
