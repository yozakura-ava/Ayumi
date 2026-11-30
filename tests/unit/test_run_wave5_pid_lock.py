"""Card f0bc9db9 scoped tests: AYUMI_ROSTER_LOCK env override + dual-roster
lock coexistence semantics (the live 2026-11-30 second-roster bring-up bug).

HR5-scoped: lock-path wiring only — no broker socket, no credential store,
no live dial, no systemd. Slot tokens only (card b3a20b79: bare digit ids
never in tracked files; secret-scan lesson from card 3ebc5f12).
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

from adapters.ctrader.pid_guard import acquire_pid_lock  # noqa: E402


class _FakeGuard:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write_pid(self):
        pass


def _roster_cfg(tmp_path, slot):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg = cfg_dir / "demo-roster.yaml"
    cfg.write_text(
        f"schema: demo_roster_v1\naccount: '{slot}'\nstrategies: []\n"
    )
    slot_dir = tmp_path / "config" / "engines" / "slot-b"
    slot_dir.mkdir(parents=True, exist_ok=True)
    # local (gitignored) slot resolution: any safe token distinct from the
    # slot alias itself proves the derived path uses the RESOLVED id.
    (slot_dir / "account.local.yaml").write_text(
        'account_id: "slot-b-resolved"\nslot: ACCT_SLOT_B\n'
    )
    return cfg


# ── AYUMI_ROSTER_LOCK override (card f0bc9db9) ──────────────────────────

def test_env_override_absolute_path_wins(monkeypatch, tmp_path):
    cfg = _roster_cfg(tmp_path, "ACCT_SLOT_B")
    seen = {}
    monkeypatch.setattr(mod, "acquire_pid_lock", lambda p: (seen.__setitem__("lock", Path(p)), _FakeGuard())[1])
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    custom = tmp_path / "custom" / "roster-b.pid"
    monkeypatch.setenv("AYUMI_ROSTER_LOCK", str(custom))
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == custom


def test_env_override_relative_path_anchors_at_canonical_root(monkeypatch, tmp_path):
    cfg = _roster_cfg(tmp_path, "ACCT_SLOT_B")
    seen = {}
    monkeypatch.setattr(mod, "acquire_pid_lock", lambda p: (seen.__setitem__("lock", Path(p)), _FakeGuard())[1])
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.setenv("AYUMI_ROSTER_LOCK", "data/custom-lock.pid")
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == tmp_path / "data" / "custom-lock.pid"


def test_env_override_empty_or_blank_is_ignored(monkeypatch, tmp_path):
    cfg = _roster_cfg(tmp_path, "ACCT_SLOT_B")
    seen = {}
    monkeypatch.setattr(mod, "acquire_pid_lock", lambda p: (seen.__setitem__("lock", Path(p)), _FakeGuard())[1])
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.setenv("AYUMI_ROSTER_LOCK", "   ")
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == tmp_path / "data" / "wave5_demo_paper_slot-b-resolved.pid"


def test_no_env_var_uses_derived_per_account_path(monkeypatch, tmp_path):
    cfg = _roster_cfg(tmp_path, "ACCT_SLOT_B")
    seen = {}
    monkeypatch.setattr(mod, "acquire_pid_lock", lambda p: (seen.__setitem__("lock", Path(p)), _FakeGuard())[1])
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    monkeypatch.setattr(mod, "REPO", tmp_path)
    monkeypatch.delenv("AYUMI_ROSTER_LOCK", raising=False)
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == tmp_path / "data" / "wave5_demo_paper_slot-b-resolved.pid"


# ── dual-roster coexistence (the live 2026-11-30 failure) ───────────────

def test_primary_legacy_path_unchanged(tmp_path):
    # The running primary roster must keep data/wave5_demo_paper.pid
    # (card constraint: no primary restart).
    assert mod.DEMO_ROSTER_LOCK == "data/wave5_demo_paper.pid"


def test_two_accounts_acquire_concurrently(tmp_path):
    lock_a = tmp_path / "data" / "wave5_demo_paper_slot-a.pid"
    lock_b = tmp_path / "data" / "wave5_demo_paper_slot-b-resolved.pid"
    with acquire_pid_lock(lock_a) as a:
        a.write_pid()
        # different account → different path → second roster NOT refused
        with acquire_pid_lock(lock_b) as b:
            b.write_pid()
            assert a._path != b._path


def test_same_account_still_refused(tmp_path):
    lock = tmp_path / "data" / "wave5_demo_paper_slot-a.pid"
    with acquire_pid_lock(lock) as first:
        first.write_pid()
        with pytest.raises(SystemExit) as exc:
            with acquire_pid_lock(lock):
                pass
        assert exc.value.code == 1
