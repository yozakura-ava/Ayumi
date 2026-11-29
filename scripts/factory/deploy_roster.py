#!/usr/bin/env python3
"""Deploy roster — FTMO staging report -> AME watched-manifest atomic drop.

Card 38eed310 (sprint 2026-11-26-ava-ftmo-dreaming Phase 2, C6).

Producer, not a deployer of live sessions: it converts
``ftmo_staging.json`` (schema ``ftmo_paper_staging_v1``, written by
``scripts/factory/ftmo_paper_stage.py``) joined against the paper roster
artifact (default ``config/engines/slot-a/demo-roster.yaml``, schema
``demo_roster_v1``) into an ``ame.slots/1`` watched-manifest and drops it
ATOMICALLY (``<target>.new`` + ``os.replace``) onto the engine's watched
path (default ``config/engines/slot-a/watched/manifest.yaml`` — the file
the ``ConfigWatcher`` polls; it can never parse a partial drop).

Frozen shapes + join/enable/gate semantics:
``docs/runbooks/deploy-roster-stub-contract.md`` (card 38eed310, Rin
review gate). Key decisions:

* Validation is REUSED, never duplicated: the produced document must pass
  the real ``ame_slots.parse_slots_config`` — a rejection is loud, names
  the field, exits 2. NEVER_APPLY keys (mode/account/kill-state) never
  travel in a hot drop.
* slot_id convention: ``f"{symbol.lower()}-{tf}-{wave_id}"`` (the
  ``ame_contract_fixture.py:106`` convention; ``tf`` is int minutes).
* DEFAULT output: every slot ``enabled: false`` (manual approve).
  ``--enable`` requires ``--authorizer <who>`` and the authorizer lands
  in the emitted log line. AUTO-ENABLE ON HOLD — no other enable path.
* Broker-health gate (CB1, Owner re-scope): before any enqueue, broker
  IPC status must be reachable AND connected (``BrokerClient.status()``
  on the default socket). Down/unreachable/not-connected -> loud exit 3,
  named stderr line, NO fallback, nothing written. ``--dry-run`` is the
  ONLY skip path (nothing is enqueued; nothing is written either).
* ``--dry-run`` prints the manifest to stdout and writes NOTHING.

Exit codes: 0 ok · 2 usage/input/validation (field named) · 3 broker gate.

CLI:
    python3 scripts/factory/deploy_roster.py --staging <ftmo_staging.json> \
        [--roster config/engines/slot-a/demo-roster.yaml] \
        [--target config/engines/slot-a/watched/manifest.yaml] \
        --wave-id <slug> [--enable --authorizer <who>] [--dry-run] [--socket PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]  # scripts/factory/ -> repo root
for _p in (REPO_ROOT / "src", REPO_ROOT / "src" / "forex_bot"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ame_slots as aslots  # noqa: E402 — real parser, reused (never duplicated)
from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.config import default_socket_path  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)

STAGING_SCHEMA = "ftmo_paper_staging_v1"
ROSTER_SCHEMA = "demo_roster_v1"
DEFAULT_ROSTER = REPO_ROOT / "config/engines/slot-a/demo-roster.yaml"
DEFAULT_TARGET = REPO_ROOT / "config/engines/slot-a/watched/manifest.yaml"
WAVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")  # ame_contract_fixture.py:30
TF_RE = re.compile(r"^M(\d+)$")

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_BROKER = 3


def _fail_input(msg: str) -> int:
    print(f"DEPLOY_ROSTER REJECT: {msg}", file=sys.stderr)
    return EXIT_INPUT


def _load_staging(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"--staging unreadable ({path}): {exc}") from exc
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--staging is not valid JSON ({path}): {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"--staging must parse to an object, got {type(doc).__name__}")
    if doc.get("schema") != STAGING_SCHEMA:
        raise ValueError(
            f"staging field 'schema' must be {STAGING_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    if not isinstance(doc.get("qualified"), list):
        raise ValueError(
            f"staging field 'qualified' must be a list, got {type(doc.get('qualified')).__name__}"
        )
    results = doc.get("results")
    if not isinstance(results, list):
        raise ValueError(
            f"staging field 'results' must be a list, got {type(results).__name__}"
        )
    return doc


def _load_roster(path: Path) -> dict:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"--roster unreadable ({path}): {exc}") from exc
    except yaml.YAMLError as exc:
        raise ValueError(f"--roster is not valid YAML ({path}): {exc}") from exc
    if not isinstance(doc, dict):
        raise ValueError(f"--roster must parse to a mapping, got {type(doc).__name__}")
    if doc.get("schema") != ROSTER_SCHEMA:
        raise ValueError(
            f"roster field 'schema' must be {ROSTER_SCHEMA!r}, got {doc.get('schema')!r}"
        )
    if not isinstance(doc.get("strategies"), list):
        raise ValueError(
            f"roster field 'strategies' must be a list, got {type(doc.get('strategies')).__name__}"
        )
    return doc


def _parse_tf(tf: str, candidate_id: str) -> int:
    m = TF_RE.match(str(tf).strip().upper())
    if not m:
        raise ValueError(f"roster candidate {candidate_id!r}: tf {tf!r} is not M<int>")
    minutes = int(m.group(1))
    if minutes <= 0:
        raise ValueError(f"roster candidate {candidate_id!r}: tf {tf!r} must be M<positive int>")
    return minutes


def build_manifest(staging: dict, roster: dict, wave_id: str, *,
                   enable: bool, authorizer: str | None) -> dict:
    """Join staging qualified ids against roster rows -> ame.slots/1 doc.

    Raises ValueError with a field-naming message on any malformed input
    (the CLI turns that into a loud exit 2). Deterministic: roster file
    order, fixed key order, no timestamps — byte-stable across runs.
    """
    results_by_id: dict[str, dict] = {}
    for row in staging.get("results") or []:
        cid = row.get("candidate_id") if isinstance(row, dict) else None
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("staging results[] row without a string 'candidate_id'")
        if cid in results_by_id:
            raise ValueError(f"staging field 'results': duplicate candidate_id {cid!r}")
        results_by_id[cid] = row

    roster_by_id: dict[str, dict] = {}
    for i, strat in enumerate(roster.get("strategies") or []):
        if not isinstance(strat, dict):
            raise ValueError(f"roster strategies[{i}] must be a mapping")
        cid = strat.get("candidate_id")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(f"roster strategies[{i}]: candidate_id must be a non-empty string")
        if cid in roster_by_id:
            raise ValueError(f"roster field 'strategies': duplicate candidate_id {cid!r}")
        roster_by_id[cid] = strat

    slots = []
    for cid in staging.get("qualified") or []:
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("staging field 'qualified': entries must be non-empty strings")
        row = results_by_id.get(cid)
        if row is None:
            raise ValueError(
                f"staging field 'qualified': candidate_id {cid!r} has no "
                "'results[]' row — staging report is internally inconsistent"
            )
        strat = roster_by_id.get(cid)
        if strat is None:
            raise ValueError(
                f"candidate_id {cid!r} qualified in staging but is absent from "
                f"the roster — never fabricating a slot; regenerate/extend the "
                "paper roster first (contract §1.2)"
            )
        staging_symbol = str(row.get("symbol") or "").strip().upper()
        roster_symbol = str(strat.get("symbol") or "").strip().upper()
        if not staging_symbol:
            raise ValueError(f"staging results[] row {cid!r}: 'symbol' missing/empty")
        if staging_symbol != roster_symbol:
            raise ValueError(
                f"candidate_id {cid!r}: symbol conflict — staging row "
                f"symbol={staging_symbol!r} vs roster row symbol={roster_symbol!r}"
            )
        family = strat.get("family")
        if not isinstance(family, str) or not family.strip():
            raise ValueError(f"roster candidate {cid!r}: 'family' must be a non-empty string")
        minutes = _parse_tf(strat.get("tf", ""), cid)
        params = strat.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError(f"roster candidate {cid!r}: 'params' must be a mapping")
        slots.append({
            # ame_contract_fixture.py:106-108 convention; tf is int minutes
            "slot_id": f"{roster_symbol.lower()}-{minutes}-{wave_id}",
            "symbol": roster_symbol,
            "timeframe": minutes,
            "strategy": family,
            "enabled": bool(enable),
            "warmup_bars": 0,
            "hopper_wave_id": wave_id,
            "params": dict(params),
        })

    comment = (
        f"deploy_roster drop — wave {wave_id} ({len(slots)} slot(s), "
        f"enabled={'true' if enable else 'false'}"
        + (f", authorizer={authorizer}" if enable else "")
        + ")"
    )
    return {"schema": aslots.SLOTS_SCHEMA, "comment": comment, "slots": slots}


def broker_gate(socket_path: str | Path | None) -> dict | int:
    """CB1 gate: broker reachable AND connected, else LOUD exit-3 refusal.

    Mirrors broker_status_or_die loudness (ctrader_broker/client.py:637):
    named stderr line + exit code 3 — returned, CLI turnstile below turns
    it into the process exit. No fallback exists.
    """
    client = BrokerClient(socket_path)
    try:
        status = client.status()
    except BrokerUnavailableError as exc:
        print(f"BROKER DOWN: {exc}", file=sys.stderr)
        return EXIT_BROKER
    except BrokerProtocolError as exc:
        print(f"BROKER PROTOCOL ERROR ({exc.error_code}): {exc}", file=sys.stderr)
        return EXIT_BROKER
    if not status.get("connected"):
        print(
            f"BROKER NOT CONNECTED: broker socket reachable but status reports "
            f"connected={status.get('connected')!r} — refusing to enqueue "
            "(fail closed, CB1; no fallback exists)",
            file=sys.stderr,
        )
        return EXIT_BROKER
    return status


def atomic_drop(doc: dict, target: Path) -> None:
    """Write <target>.new (fsync) then os.replace — the watcher protocol.

    The rename is atomic, so the watcher's full read observes either the
    complete old or the complete new manifest; a partial file is unparseable
    by construction (contract §4).
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".new")
    payload = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def run_cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="FTMO staging + paper roster -> AME watched-manifest atomic drop")
    ap.add_argument("--staging", type=Path, required=True,
                    help="ftmo_staging.json (ftmo_paper_staging_v1)")
    ap.add_argument("--roster", type=Path, default=DEFAULT_ROSTER,
                    help="paper roster artifact (demo_roster_v1)")
    ap.add_argument("--target", type=Path, default=DEFAULT_TARGET,
                    help="watched manifest path (atomic drop target)")
    ap.add_argument("--wave-id", required=True,
                    help="wave slug [A-Za-z0-9_-]+ (receipt wave_id; slot ids embed it)")
    ap.add_argument("--enable", action="store_true",
                    help="emit enabled:true slots — REQUIRES --authorizer")
    ap.add_argument("--authorizer", default=None,
                    help="who authorized --enable (lands in the emitted log line)")
    ap.add_argument("--socket", default=None,
                    help="broker IPC socket override (default: ctrader_broker.config)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the manifest to stdout, write NOTHING, skip the broker gate")
    args = ap.parse_args(argv)

    if args.enable and not (args.authorizer or "").strip():
        print("DEPLOY_ROSTER REJECT: --enable requires --authorizer <who> "
              "(the authorizer identity lands in the emitted log line; "
              "AUTO-ENABLE ON HOLD)", file=sys.stderr)
        return EXIT_INPUT
    if args.authorizer and not args.enable:
        print("DEPLOY_ROSTER REJECT: --authorizer requires --enable "
              "(no authorizer is recorded for a disabled-slots drop)",
              file=sys.stderr)
        return EXIT_INPUT
    if not WAVE_ID_RE.match(args.wave_id):
        print(f"DEPLOY_ROSTER REJECT: --wave-id {args.wave_id!r} is not a slug "
              "([A-Za-z0-9_-]+)", file=sys.stderr)
        return EXIT_INPUT

    try:
        staging = _load_staging(args.staging)
        roster = _load_roster(args.roster)
        doc = build_manifest(staging, roster, args.wave_id,
                             enable=args.enable, authorizer=args.authorizer)
    except ValueError as exc:
        return _fail_input(str(exc))

    # NEVER-APPLY + schema gate at the MANIFEST boundary: the produced doc
    # must pass the REAL parser (ame_slots.py:86 enforces NEVER_APPLY_KEYS
    # on the hot-drop document — input documents' same-named fields, e.g.
    # staging 'mode': paper_only or roster 'account', are legitimate schema
    # fields and are never copied into slots/manifest by build_manifest's
    # whitelist construction). A manifest parse_slots_config would reject is
    # never written (contract §2.1/§2.4).
    try:
        aslots.parse_slots_config(doc)
    except aslots.SlotConfigError as exc:
        return _fail_input(f"produced manifest rejected by parse_slots_config: {exc}")

    if args.dry_run:
        print(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), end="")
        print(f"# dry-run: nothing written (broker gate skipped — nothing enqueued)")
        print(f"# target would be: {args.target}")
        return EXIT_OK

    # CB1 broker-health gate BEFORE any enqueue (Owner re-scope).
    gate = broker_gate(args.socket)
    if isinstance(gate, int):
        return gate

    atomic_drop(doc, args.target)
    authorizer = args.authorizer if args.enable else "none"
    print(f"[deploy_roster] "
          f"{'ENABLE' if args.enable else 'DROP'} "
          f"authorizer={authorizer} wave={args.wave_id} "
          f"slots={len(doc['slots'])} enabled={str(args.enable).lower()} "
          f"target={args.target}")
    for slot in doc["slots"]:
        state = "ENABLED" if slot["enabled"] else "disabled"
        print(f"[deploy_roster] slot {slot['slot_id']} symbol={slot['symbol']} "
              f"tf={slot['timeframe']} strategy={slot['strategy']} {state}")
    print(f"[deploy_roster] dropped atomically ({args.target}.new -> "
          f"{args.target}); watcher applies within its poll budget (<5s p95)")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(run_cli())
