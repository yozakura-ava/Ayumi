#!/usr/bin/env python3
"""Waitless CI run watcher for yozakura-ava/Ayumi (card 963c8723-63cc-4c92-922b-498c00f83a60).

Host-side, no-LLM: run from a systemd user timer every 5 minutes.
For each OPEN PR with CONCLUDED checks:
  - GREEN + clearance pair data/build-rin-reviews/<card-uuid-from-DELEG-REF>-cleared.json
    (build_sha == PR head) + DELEG-REF trailer in the head commit body
    -> merge via gh api with the SAME DELEG-REF body trailer, receipt to
    data/ci-watch/merge-queue.jsonl.
  - RED -> append failing check node names to data/ci-watch/red-queue.jsonl.
  - Anything ambiguous (checks incomplete, no clearance, head moved, missing DELEG-REF)
    -> skip + log to data/ci-watch/watcher.log.
Safety: never force-pushes, never merges without a matching clearance pair,
operates only on yozakura-ava/Ayumi, kill switch data/ci-watch/DISABLED.

Canonical clearance-pair path at runtime: the canonical workspace
/home/ava-agent/.openclaw/workspace/data/build-rin-reviews/ (pairs are written
there by the review lane); override with --reviews-dir for tests.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = "yozakura-ava/Ayumi"
CANONICAL_REVIEWS_DIR = Path("/home/ava-agent/.openclaw/workspace/data/build-rin-reviews")


def log(state_dir: Path, msg: str) -> None:
    line = f"{now_iso()} {msg}"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with (state_dir / "watcher.log").open("a") as fh:
            fh.write(line + "\n")
    except OSError:
        print(line, file=sys.stderr)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def parse_deleg_ref(body: str) -> str | None:
    """Extract the DELEG-REF card uuid from a commit/merge message body."""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("DELEG-REF:"):
            value = line.split(":", 1)[1].strip()
            return value or None
    return None


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def classify_checks(checks: list[dict[str, Any]]) -> str:
    """Return 'green' | 'red' | 'pending' from a gh pr view statusCheckRollup list.

    Each entry has 'conclusion' (null while running) and may be a CheckRun or
    a StatusContext; use 'conclusion' when present, else 'state' (expected).
    """
    if not checks:
        return "pending"
    conclusions: list[str] = []
    for check in checks:
        # A CheckRun's conclusion; a StatusContext uses 'state'.
        concl = check.get("conclusion")
        if concl is None and "state" in check:
            concl = check.get("state")
        if concl is None or concl.upper() in ("PENDING", "IN_PROGRESS", "QUEUED", "EXPECTED"):
            return "pending"
        conclusions.append(concl.upper())
    if any(c in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR") for c in conclusions):
        return "red"
    if all(c == "SUCCESS" for c in conclusions):
        return "green"
    return "pending"


def failing_nodes(checks: list[dict[str, Any]]) -> list[str]:
    nodes = []
    for check in checks:
        concl = (check.get("conclusion") or check.get("state") or "").upper()
        if concl in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR"):
            nodes.append(check.get("name") or check.get("context") or "unknown")
    return nodes


def load_clearance(reviews_dir: Path, card: str, head_sha: str) -> dict[str, Any] | None:
    """Load a clearance pair; returns None when missing or build_sha mismatch."""
    path = reviews_dir / f"{card}-cleared.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if str(data.get("build_sha", "")).lower() != head_sha.lower():
        return None
    return data


def decide_pr(
    pr: dict[str, Any],
    checks: list[dict[str, Any]],
    commit_body: str,
    reviews_dir: Path,
) -> tuple[str, dict[str, Any]]:
    """Pure decision logic. Returns (action, detail).

    action in {merge, queue_red, skip}; detail carries structured payload for
    receipts/queues/tests.
    """
    head = pr.get("headRefOid") or pr.get("head_sha") or ""
    number = pr.get("number")
    verdict = classify_checks(checks)
    if verdict == "pending":
        return "skip", {"reason": "checks_not_concluded", "pr": number}
    card = parse_deleg_ref(commit_body)
    if verdict == "red":
        return "queue_red", {"pr": number, "head": head, "failing": failing_nodes(checks)}
    # green from here
    if not card:
        return "skip", {"reason": "missing_deleg_ref", "pr": number, "head": head}
    clearance = load_clearance(reviews_dir, card, head)
    if clearance is None:
        return "skip", {"reason": "no_matching_clearance", "pr": number, "head": head, "card": card}
    return "merge", {
        "pr": number,
        "head": head,
        "card": card,
        "deleg_ref": card,
        "reviewer": clearance.get("reviewer", "unknown"),
    }


def merge_pr(pr_number: int, deleg_ref: str) -> tuple[bool, str]:
    """Merge via gh api with the DELEG-REF body trailer (never --admin)."""
    message = f"Auto-merge PR #{pr_number} on green CI + Rin clearance\n\nDELEG-REF: {deleg_ref}\n"
    proc = run(
        [
            "gh", "api", "-X", "PUT", f"repos/{REPO}/pulls/{pr_number}/merge",
            "-f", "merge_method=merge",
            "-f", f"commit_message={message}",
        ],
        timeout=120,
    )
    if proc.returncode == 0:
        return True, proc.stdout[:200]
    return False, (proc.stderr or proc.stdout)[:400]


def run_url_for(repo_root: Path, head: str) -> str:
    """Best-effort run URL for a failing head (empty on any failure)."""
    proc = run(["gh", "run", "list", "--repo", REPO, "--commit", head,
                "--limit", "1", "--json", "url"])
    try:
        runs = json.loads(proc.stdout)
        return runs[0]["url"] if runs else ""
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo-root", default=str(Path.home() / "projects/Ayumi"))
    ap.add_argument(
        "--reviews-dir",
        default=str(CANONICAL_REVIEWS_DIR),
        help="Clearance-pair directory (canonical: ~/.openclaw/workspace/data/build-rin-reviews)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Decide and log, never merge")
    args = ap.parse_args(argv)

    repo_root = Path(args.repo_root)
    state_dir = repo_root / "data" / "ci-watch"
    reviews_dir = Path(args.reviews_dir)

    kill_switch = state_dir / "DISABLED"
    if kill_switch.exists():
        print("kill switch present; exiting")
        return 0

    # Cheap idempotence probe: nothing to do when we already ran seconds ago
    # and nothing changed is handled naturally — the poll itself is cheap
    # (~1 gh call per open PR). Still stamp last-run for diagnostics.
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "last-run").write_text(now_iso() + "\n")

    proc = run(["gh", "pr", "list", "--repo", REPO, "--state", "open", "--limit", "20",
                "--json", "number,headRefOid,headRefName,title"])
    if proc.returncode != 0:
        log(state_dir, f"gh pr list failed: {proc.stderr[:200]}")
        return 1
    try:
        prs = json.loads(proc.stdout)
    except json.JSONDecodeError:
        log(state_dir, "gh pr list returned non-JSON")
        return 1
    if not prs:
        return 0

    merges = reds = skips = 0
    for pr in prs:
        number = pr["number"]
        rollup = run(["gh", "pr", "view", str(number), "--repo", REPO,
                      "--json", "statusCheckRollup,headRefOid"])
        if rollup.returncode != 0:
            log(state_dir, f"PR #{number}: view failed, skip ({rollup.stderr[:120]})")
            skips += 1
            continue
        try:
            info = json.loads(rollup.stdout)
        except json.JSONDecodeError:
            skips += 1
            continue
        checks = info.get("statusCheckRollup") or []
        head = info.get("headRefOid", "")
        commit = run(["git", "-C", str(repo_root), "log", "-1", "--format=%B", head])
        body = commit.stdout if commit.returncode == 0 else ""
        action, detail = decide_pr(pr | {"headRefOid": head}, checks, body, reviews_dir)

        if action == "merge":
            if args.dry_run:
                log(state_dir, f"PR #{number}: DRY-RUN would merge {detail}")
                skips += 1
                continue
            ok, out = merge_pr(number, detail["deleg_ref"])
            if ok:
                append_jsonl(state_dir / "merge-queue.jsonl", {
                    "pr": number, "sha": detail["head"], "card": detail["card"],
                    "ts": now_iso(),
                })
                log(state_dir, f"PR #{number}: merged (DELEG-REF {detail['card']})")
                merges += 1
            else:
                log(state_dir, f"PR #{number}: merge FAILED: {out}")
                skips += 1
        elif action == "queue_red":
            run_url = run_url_for(repo_root, detail["head"])
            append_jsonl(state_dir / "red-queue.jsonl", {
                "pr": detail["pr"], "head": detail["head"],
                "failing": detail["failing"], "run_url": run_url, "ts": now_iso(),
            })
            log(state_dir, f"PR #{number}: RED queued nodes={detail['failing']}")
            reds += 1
        else:
            log(state_dir, f"PR #{number}: skip ({detail.get('reason')})")
            skips += 1

    log(state_dir, f"summary merges={merges} red={reds} skips={skips} dry_run={args.dry_run}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
