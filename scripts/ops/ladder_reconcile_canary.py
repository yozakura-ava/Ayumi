#!/usr/bin/env python3
"""Read-only pre-start replay of the deployed ladder reconcile path.

The state file is the saved exit-plan state and ``--snapshot`` is an
account-scoped positions capture.  The ladder controller is imported from
this repository; close/amend executors are recorders, never broker calls.

Exit 0 means replay is clean.  Exit 1 means replay would act or warn and the
roster start must be refused.  Exit 2 means the check itself could not run.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys
import time


# Make invocation independent of the caller's current directory while keeping
# the replay tied to the ladder implementation shipped by this repository.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src"
_PACKAGE_SRC = _SRC / "forex_bot"
# Ayumi's adapter keeps ``ctrader_broker`` and ``core`` as top-level
# imports, so expose the repository package directory as well as ``src``.
for _path in (_PACKAGE_SRC, _SRC):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _run(state_path: Path, snapshot_path: Path, label: str) -> int:
    from forex_bot.adapters.ctrader import ladder as ladder_mod
    from forex_bot.adapters.ctrader.ladder import L1_OWNER_CONFIG, LadderController

    with state_path.open(encoding="utf-8") as handle:
        state = json.load(handle)
    with snapshot_path.open(encoding="utf-8") as handle:
        capture = json.load(handle)
    snapshots = state["snapshots"] if isinstance(state, dict) else state
    rows = capture.get("positions") or []
    live = {str(row["position_id"]): float(row["volume_lots"]) for row in rows}

    closes: list[tuple] = []
    amends: list[tuple] = []
    log_lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_lines.append(f"{record.levelname}: {record.getMessage()}")

    logger = logging.getLogger("forex_bot.adapters.ctrader.ladder")
    handler = Capture()
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        def closer(pid, vol, symbol=None):
            closes.append((str(pid), vol, symbol))
            return True

        def amender(pid, sl, tp):
            amends.append((str(pid), sl, tp))
            return True

        controller = LadderController(
            L1_OWNER_CONFIG,
            closer,
            amender,
            persist_hook=lambda: None,
            positions_accessor=lambda pid: live.get(str(pid)),
            time_fn=time.time,
        )
        print(f"== CANARY {label} code={ladder_mod.__file__}")
        print(f"   state={state_path} snapshots={len(snapshots)} live_rows={len(live)}")
        restored = controller.restore(snapshots, None)
        controller.reconcile_volumes(live, full_coverage=True)
        states = getattr(controller, "_states", {})
        after = len(states)
        missing = sorted(set(live) - set(states))

        bad_words = ("CRITICAL", "WARNING", "ERROR", "external close", "CONFIRMED", "unit-unproven", "malformed")
        flagged = [line for line in log_lines if any(word in line for word in bad_words)]
        for line in log_lines:
            print("   log:", line[:230])
        print(f"   restored={restored} states_after={after} closes={len(closes)} amends={len(amends)}")
        for close in closes:
            print("   WOULD CLOSE:", close)
        for amend in amends:
            print("   WOULD AMEND:", amend)
        print(f"   open at broker with no ladder state (left untouched by the ladder): {missing or 'none'}")

        expected = len(snapshots)
        if closes or amends or flagged or after != expected:
            print(f"CANARY FAIL — a roster started on this pairing would act or warn (states {after} != {expected}).")
            return 1
        print("CANARY PASS — the startup replay changes nothing.")
        return 0
    finally:
        logger.removeHandler(handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    try:
        return _run(args.state, args.snapshot, args.label)
    except Exception as exc:  # noqa: BLE001 — a pre-start check must fail closed
        print(f"CANARY ERROR — replay could not run: {exc!r}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
