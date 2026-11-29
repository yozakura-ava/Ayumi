"""Card A1 (4aca247b) scoped tests: per-account demo-roster pid lock.

HR5-scoped: exercises only the lock-path derivation, account-id
validation, and real fcntl lock semantics against ``tmp_path`` trees —
no broker socket, no credential store, no live dial, no systemd.

ADR-1 (card A1 re-scope): one runner process PER ACCOUNT.
  * distinct accounts → distinct lock paths, cross-account second start
    ALLOWED at the lock level;
  * same account → same lock path, duplicate start REFUSED.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

from adapters.ctrader.pid_guard import acquire_pid_lock  # noqa: E402

ACCT_SLOT_A = 11111111  # fake test id (card b3a20b79: real numbers never in tracked files)


# ── per-account lock-path derivation ────────────────────────────────────

def test_lock_paths_distinct_per_account(tmp_path):
    a = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    b = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_B")
    assert a != b
    assert a == tmp_path / "data" / "wave5_demo_paper_ACCT_SLOT_A.pid"
    assert b == tmp_path / "data" / "wave5_demo_paper_ACCT_SLOT_B.pid"


def test_account_id_from_config_prefers_account_key(tmp_path):
    # non-slot numeric ids pass through unchanged
    assert mod._account_id_from_config({"account": ACCT_SLOT_A}, repo_root=tmp_path) == str(ACCT_SLOT_A)
    assert mod._account_id_from_config({"account_id": ACCT_SLOT_A}, repo_root=tmp_path) == str(ACCT_SLOT_A)
    # slot tokens resolve via the gitignored local config (fake id, tmp tree)
    slot_b = tmp_path / "config" / "engines" / "slot-b"
    slot_b.mkdir(parents=True)
    (slot_b / "account.local.yaml").write_text('account_id: "22222222"\nslot: ACCT_SLOT_B\n')
    assert mod._account_id_from_config({"account_id": "ACCT_SLOT_B"}, repo_root=tmp_path) == "22222222"


@pytest.mark.parametrize("bad", [
    "../../etc/passwd",
    "a/b",
    "a\\b",
    "..",
    ".",
    "ACCT_SLOT_A;",
    "acct id",
    "",
])
def test_unsafe_account_id_fails_closed(bad):
    with pytest.raises(SystemExit) as exc:
        mod._account_id_from_config({"account": bad})
    assert exc.value.code == 2


def test_missing_account_id_fails_closed():
    with pytest.raises(SystemExit) as exc:
        mod._account_id_from_config({})
    assert exc.value.code == 2


def test_lock_path_helper_rejects_unsafe_id_standalone(tmp_path):
    with pytest.raises(ValueError):
        mod.demo_roster_lock_path(tmp_path, "../escape")


# ── real fcntl lock semantics (no broker, tmp_path only) ────────────────

def test_same_account_duplicate_start_refused(tmp_path):
    lock = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    with acquire_pid_lock(lock) as first:
        first.write_pid()
        # A second same-account start hits the SAME lock path and is
        # refused (pid_guard exits 1 on a live holder).
        with pytest.raises(SystemExit) as exc:
            with acquire_pid_lock(lock) as second:
                second.write_pid()
        assert exc.value.code == 1


def test_cross_account_second_start_allowed_at_lock_level(tmp_path):
    lock_a = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    lock_b = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_B")
    with acquire_pid_lock(lock_a) as a:
        a.write_pid()
        # Different account → different lock path → NOT refused.
        with acquire_pid_lock(lock_b) as b:
            b.write_pid()
            assert a._path != b._path


def test_legacy_mode_keeps_fixed_lock_path(tmp_path):
    # --legacy keeps the historical fixed path (backward compat).
    assert (tmp_path / mod.DEMO_ROSTER_LOCK) == tmp_path / "data" / "wave5_demo_paper.pid"


def test_main_wires_per_account_lock_from_config(tmp_path, monkeypatch, caplog):
    """main() derives the per-account lock path from the --config file."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    cfg = cfg_dir / "demo-roster.yaml"
    cfg.write_text("schema: demo_roster_v1\naccount: 'ACCT_SLOT_B'\n"
                   "strategies: []\n")

    import adapters.ctrader.pid_guard as pg  # noqa: F401  (existence probe)

    class _FakeGuard:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write_pid(self):
            pass

    seen = {}

    def _fake_acquire(path):
        seen["lock"] = Path(path)
        return _FakeGuard()

    # slot token resolves via the tmp tree's gitignored local config
    slot_b = tmp_path / "config" / "engines" / "slot-b"
    slot_b.mkdir(parents=True)
    (slot_b / "account.local.yaml").write_text('account_id: "22222222"\nslot: ACCT_SLOT_B\n')
    monkeypatch.setattr(mod, "REPO", tmp_path)

    # main imported acquire_pid_lock by-name → patch on the runner module.
    monkeypatch.setattr(mod, "acquire_pid_lock", _fake_acquire)

    # _run loads the credential store before dry-run exits; stub _run
    # entirely: this test targets main's lock wiring only.
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == tmp_path / "data" / "wave5_demo_paper_22222222.pid"
