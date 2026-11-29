#!/usr/bin/env python3
"""One-shot cTrader deal-history exporter via the broker IPC socket.

Card 21f19906 (AC2): pull the FULL server-truth deal history for the
cTrader demo account from the broker's IPC surface (method
``deals-history``, card 21f19906) and write a versioned JSONL export +
sha256. This script NEVER opens a cTrader session and never imports the
adapter's direct-connect feed/API client classes (RULE #1 — the broker
owns THE connection; single-session rule is standing).

Flow:
    BrokerClient.deals_history(from_ms, to_ms)   # keyset auto-paging
    → data/exports/ctrader_deals_<account>_<ts>.jsonl
    → <file>.sha256  (sha256sum-compatible: "<hex>  <basename>")

Export format (versioned JSONL, UTF-8):
    line 1  header  {"schema": "ayumi.ctrader-deals", "version": 1, ...}
    line 2+ deals   one broker-served deal row per line (as served —
                    raw money ints + money_digits; scaling is the
                    consumer's job, never silently baked in)

Usage:
    PYTHONPATH=src/forex_bot:src .venv/bin/python scripts/ctrader_deal_history.py \
        [--from 2026-11-24T00:00:00Z] [--to <ISO-UTC>] [--account ACCT_SLOT_A] \
        [--socket PATH] [--out-dir DIR] [--page-limit N] [--max-pages N]

Exit taxonomy:
    0 export written + sha256 verified (row count printed)
    2 bad CLI args (unparseable/naive ISO timestamps, shape validation)
    3 broker unavailable / E_NOT_CONNECTED (broker down or session down)
    4 wire-contract violation (BrokerProtocolError from the paged pull)
    1 unexpected failure (loud, never silent)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]


def _default_account() -> int:
    """Slot alias ACCT_SLOT_A → real id from gitignored local config (card b3a20b79)."""
    import sys

    sys.path.insert(0, str(REPO / "src"))
    from forex_bot.slot_accounts import resolve_account

    return int(resolve_account(REPO, "ACCT_SLOT_A"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))
sys.path.insert(0, str(REPO / "src"))

from ctrader_broker import protocol  # noqa: E402 (path bootstrap)
from ctrader_broker.client import (  # noqa: E402
    DEFAULT_MAX_DEALS_PAGES,
    BrokerClient,
)
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)

#: Card 21f19906 dispatch envelope: the books to close start at the
#: polluted Nov-24 pre-ledger block. Default window start; --from overrides.
DEFAULT_FROM_ISO = "2026-11-24T00:00:00Z"

#: Export schema identity (frozen; consumers key on schema+version).
EXPORT_SCHEMA = "ayumi.ctrader-deals"
EXPORT_VERSION = 1


def iso_to_ms(value: str, *, flag: str) -> int:
    """Strict ISO-8601 UTC → epoch-milliseconds.

    Accepts ``...Z`` and explicit ``+00:00``-style offsets. A naive
    timestamp (no offset) is REFUSED (exit-2 shape error): ambiguity
    about UTC-ness is exactly how books get closed wrong.
    """
    text = value.strip()
    if text.endswith(("z", "Z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        print(
            f"{flag}: not a valid ISO-8601 timestamp: {value!r} ({exc})",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    if dt.tzinfo is None:
        print(
            f"{flag}: timestamp must carry an explicit UTC offset "
            f"(Z or +00:00); naive {value!r} refused",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return int(dt.timestamp() * 1000)


def ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()


def build_header(
    *,
    account_id: int,
    from_ms: int,
    to_ms: int,
    pulled_at_utc: str,
    count: int,
    pages: int,
    as_of: str,
) -> dict[str, Any]:
    """Header line for the versioned export (EXACT frozen key set)."""
    return {
        "schema": EXPORT_SCHEMA,
        "version": EXPORT_VERSION,
        "account_id": int(account_id),
        "from_ms": int(from_ms),
        "to_ms": int(to_ms),
        "from_utc": ms_to_iso(from_ms),
        "to_utc": ms_to_iso(to_ms),
        "pulled_at_utc": pulled_at_utc,
        "count": int(count),
        "pages": int(pages),
        "as_of": str(as_of),
        "source": "broker-ipc:deals-history",
    }


def export_path(out_dir: Path, account_id: int, now_utc: datetime) -> Path:
    stamp = now_utc.strftime("%Y%m%dT%H%M%SZ")
    return out_dir / f"ctrader_deals_{int(account_id)}_{stamp}.jsonl"


def write_export(path: Path, header: dict[str, Any], deals: list[dict]) -> str:
    """Write the versioned JSONL atomically; return the sha256 hex of the
    final file bytes and drop a sha256sum-compatible ``<file>.sha256``.

    Deal rows are written AS SERVED (never re-keyed, never re-scaled):
    the export is evidence, and evidence must not be laundered on the
    way to disk.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(header, separators=(",", ":")) + "\n")
            for deal_row in deals:
                fh.write(json.dumps(deal_row, separators=(",", ":")) + "\n")
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        os.replace(tmp, path)  # atomic: no half-written export survives
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    sha_path = path.with_name(path.name + ".sha256")
    sha_path.write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return digest


def pull_deals(
    client: BrokerClient,
    *,
    from_ms: int,
    to_ms: int,
    account_id: int | None,
    page_limit: int,
    max_pages: int,
    timeout_s: float,
) -> dict[str, Any]:
    """One full paged pull over the broker IPC (thin, testable wrapper)."""
    return client.deals_history(
        from_ms,
        to_ms,
        page_limit=page_limit,
        max_pages=max_pages,
        timeout_s=timeout_s,
        account_id=account_id,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export cTrader deal history via the broker IPC socket "
        "(card 21f19906; RULE #1 — no direct cTrader session).",
    )
    parser.add_argument("--from", dest="from_iso", default=DEFAULT_FROM_ISO,
                        metavar="ISO-UTC",
                        help=f"window start (default {DEFAULT_FROM_ISO})")
    parser.add_argument("--to", dest="to_iso", default=None, metavar="ISO-UTC",
                        help="window end (default: now, UTC)")
    parser.add_argument("--account", type=int,
                        default=_default_account(),
                        help="cTrader account id (default: ACCT_SLOT_A, resolved "
                             "from the gitignored local slot config)")
    parser.add_argument("--socket", default=None, metavar="PATH",
                        help="broker IPC socket (default: broker config default)")
    parser.add_argument("--out-dir", default=None, metavar="DIR",
                        help=f"export directory (default {REPO / 'data' / 'exports'})")
    parser.add_argument("--page-limit", type=int,
                        default=None, metavar="N",
                        help="deals per page (default: protocol cap)")
    parser.add_argument("--max-pages", type=int, default=None, metavar="N",
                        help="per-call paging budget (default: client default)")
    parser.add_argument("--timeout-s", type=float, default=10.0, metavar="S",
                        help="per-page IPC budget (default 10.0)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    from_ms = iso_to_ms(args.from_iso, flag="--from")
    to_ms = (
        iso_to_ms(args.to_iso, flag="--to")
        if args.to_iso
        else int(datetime.now(timezone.utc).timestamp() * 1000)
    )
    if to_ms < from_ms:
        print("deals-history: --to is before --from", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir) if args.out_dir else REPO / "data" / "exports"
    now_utc = datetime.now(timezone.utc)

    client = BrokerClient(args.socket, timeout_s=args.timeout_s)
    try:
        result = pull_deals(
            client,
            from_ms=from_ms,
            to_ms=to_ms,
            account_id=args.account,
            page_limit=args.page_limit if args.page_limit is not None
            else protocol.MAX_DEALS_PER_PAGE,
            max_pages=args.max_pages if args.max_pages is not None
            else DEFAULT_MAX_DEALS_PAGES,
            timeout_s=args.timeout_s,
        )
    except BrokerUnavailableError as exc:
        print(f"deals-history: broker unavailable: {exc}", file=sys.stderr)
        return 3
    except BrokerProtocolError as exc:
        print(f"deals-history: wire-contract violation: {exc}", file=sys.stderr)
        return 4

    deals = result.get("deals") or []
    header = build_header(
        account_id=args.account,
        from_ms=from_ms,
        to_ms=to_ms,
        pulled_at_utc=now_utc.isoformat(),
        count=len(deals),
        pages=int(result.get("pages", 0)),
        as_of=str(result.get("as_of", "")),
    )
    path = export_path(out_dir, args.account, now_utc)
    digest = write_export(path, header, deals)

    print(
        f"deals-history: wrote {len(deals)} deals over {header['pages']} "
        f"page(s) → {path}"
    )
    print(f"deals-history: sha256 {digest}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 — exit taxonomy: loud, never silent
        print(f"deals-history: unexpected failure: {exc}", file=sys.stderr)
        raise SystemExit(1)
