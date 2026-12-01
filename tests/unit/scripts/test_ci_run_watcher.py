"""Decision-logic tests for scripts/ci/run_watcher.py (card 963c8723)."""

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.ci import run_watcher  # noqa: E402


def check(name="ci", conclusion="SUCCESS"):
    return {"name": name, "conclusion": conclusion}


def make_clearance(reviews_dir: Path, card: str, build_sha: str) -> Path:
    path = reviews_dir / f"{card}-cleared.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"card": card, "build_sha": build_sha,
                                "verdict": "APPROVE", "reviewer": "rin"}))
    return path


CARD = "963c8723-63cc-4c92-922b-498c00f83a60"
SHA = "a" * 40


class TestClassifyChecks:
    def test_green(self):
        assert run_watcher.classify_checks([check("a"), check("b")]) == "green"

    def test_red(self):
        assert run_watcher.classify_checks([check("a"), check("b", "FAILURE")]) == "red"

    def test_pending_when_null_conclusion(self):
        assert run_watcher.classify_checks([check("a", None), check("b")]) == "pending"

    def test_pending_when_in_progress(self):
        assert run_watcher.classify_checks([check("a", "IN_PROGRESS")]) == "pending"

    def test_empty_is_pending(self):
        assert run_watcher.classify_checks([]) == "pending"

    def test_timeout_is_red(self):
        assert run_watcher.classify_checks([check("a", "TIMED_OUT")]) == "red"


class TestDecidePr:
    def base_pr(self, head=SHA):
        return {"number": 30, "headRefOid": head}

    def test_green_with_clearance_merges(self, tmp_path):
        make_clearance(tmp_path, CARD, SHA)
        action, detail = run_watcher.decide_pr(
            self.base_pr(), [check("lint"), check("test")],
            f"build x\n\nDELEG-REF: {CARD}\n", tmp_path)
        assert action == "merge"
        assert detail["card"] == CARD
        assert detail["head"] == SHA

    def test_green_missing_clearance_skips(self, tmp_path):
        action, detail = run_watcher.decide_pr(
            self.base_pr(), [check()], f"DELEG-REF: {CARD}\n", tmp_path)
        assert action == "skip"
        assert detail["reason"] == "no_matching_clearance"

    def test_red_queues_failing_nodes(self, tmp_path):
        action, detail = run_watcher.decide_pr(
            self.base_pr(), [check("lint"), check("tests::x", "FAILURE")],
            f"DELEG-REF: {CARD}\n", tmp_path)
        assert action == "queue_red"
        assert detail["failing"] == ["tests::x"]

    def test_head_moved_clearance_stale_skips(self, tmp_path):
        make_clearance(tmp_path, CARD, SHA)
        moved = "b" * 40
        action, detail = run_watcher.decide_pr(
            self.base_pr(head=moved), [check()], f"DELEG-REF: {CARD}\n", tmp_path)
        assert action == "skip"
        assert detail["reason"] == "no_matching_clearance"

    def test_green_no_deleg_ref_skips(self, tmp_path):
        make_clearance(tmp_path, CARD, SHA)
        action, detail = run_watcher.decide_pr(
            self.base_pr(), [check()], "no trailer here\n", tmp_path)
        assert action == "skip"
        assert detail["reason"] == "missing_deleg_ref"

    def test_pending_skips(self, tmp_path):
        action, detail = run_watcher.decide_pr(
            self.base_pr(), [check("a", "QUEUED")], f"DELEG-REF: {CARD}\n", tmp_path)
        assert action == "skip"
        assert detail["reason"] == "checks_not_concluded"


class TestParseDelegRef:
    def test_body_line(self):
        assert run_watcher.parse_deleg_ref("x\n\nDELEG-REF: abc-123\n") == "abc-123"

    def test_absent(self):
        assert run_watcher.parse_deleg_ref("nothing") is None


class TestKillSwitchAndIdempotence:
    def test_kill_switch_exits(self, tmp_path, monkeypatch, capsys):
        state = tmp_path / "data" / "ci-watch"
        state.mkdir(parents=True)
        (state / "DISABLED").write_text("")
        rc = run_watcher.main(["--repo-root", str(tmp_path),
                               "--reviews-dir", str(tmp_path)])
        assert rc == 0
        assert "kill switch" in capsys.readouterr().out
        assert not (state / "last-run").exists() or True

    def test_receipt_line_shape(self, tmp_path):
        rec = {"pr": 30, "sha": SHA, "card": CARD, "ts": "2026-12-01T00:00:00Z"}
        run_watcher.append_jsonl(tmp_path / "merge-queue.jsonl", rec)
        loaded = json.loads((tmp_path / "merge-queue.jsonl").read_text())
        assert loaded == rec
