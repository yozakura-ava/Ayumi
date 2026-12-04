"""Tests for scripts/roster_restart_preflight.py (card ff44d3b8 part B).

Fixtures are built under /var/tmp (never the real live tree, never tmp_path —
harness note / card ce0ca25f lineage). No test touches
/home/ava-agent/services/ayumi-engine or any real credential store, and no
test invokes systemctl.
"""

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "roster_restart_preflight.py"

spec = importlib.util.spec_from_file_location("roster_restart_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)

FIXTURE_ROOT = Path("/var/tmp/ff44d3b8-preflight-tests")


def make_tree(tmp: Path, *, creds: object | None = "good", env_lines: str = "",
              config: str | None = "roster: slot-a\n") -> Path:
    tree = tmp / "live-tree"
    (tree / "data").mkdir(parents=True, exist_ok=True)
    if creds == "good":
        creds_data = {
            "version": 1,
            "client_id": "x" * 8,
            "client_secret": "y" * 8,
            "access_token": "z" * 8,
            "account_id": "12345",
        }
        (tree / "data" / ".credentials").write_text(json.dumps(creds_data))
    elif isinstance(creds, Exception):
        (tree / "data" / ".credentials").write_text("not json at all {{{")
    elif creds is not None:
        (tree / "data" / ".credentials").write_text(json.dumps(creds))
    if env_lines:
        (tree / ".env").write_text(env_lines)
    if config is not None:
        (tree / "demo-roster.yaml").write_text(config)
    return tree


CONFIG_PATH = "/var/tmp/fake/demo-roster.yaml"  # overridden per-test


@pytest.fixture()
def var_tmp_dir():
    d = FIXTURE_ROOT / os.urandom(6).hex()
    d.mkdir(parents=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


GOOD_ENV = "# comment line\nOTHER_KEY=1\nCTRADER_OPENAPI_CLIENT_ID=\n"

LEGACY_ENV = GOOD_ENV + "CTRADER_OPENAPI_ACCESS_TOKEN=some-real-token\n"


def test_pass_on_good_store(var_tmp_dir):
    tree = make_tree(var_tmp_dir)
    cfg = str(tree / "demo-roster.yaml")
    failed, notes = preflight.run_checks(tree, cfg)
    assert failed == []
    assert notes == []


def test_fail_missing_store(var_tmp_dir):
    tree = make_tree(var_tmp_dir, creds=None)
    cfg = str(tree / "demo-roster.yaml")
    failed, _ = preflight.run_checks(tree, cfg)
    assert "cred_store_exists" in failed


def test_fail_store_is_directory(var_tmp_dir):
    tree = make_tree(var_tmp_dir, creds=None)
    (tree / "data" / ".credentials").mkdir()
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "cred_store_exists" in failed


def test_fail_corrupt_store(var_tmp_dir):
    tree = make_tree(var_tmp_dir, creds=ValueError("corrupt"))
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "cred_store_parses" in failed


def test_fail_wrong_version(var_tmp_dir):
    tree = make_tree(var_tmp_dir, creds={"version": 99, "client_id": "a", "client_secret": "b",
                                         "access_token": "c", "account_id": "d"})
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "cred_store_parses" in failed


def test_fail_missing_field_named_publicly_only(var_tmp_dir):
    creds = {"version": 1, "client_id": "a", "client_secret": "b", "access_token": "", "account_id": "d"}
    tree = make_tree(var_tmp_dir, creds=creds)
    failed, notes = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "cred_store_fields" in failed
    joined = " ".join(notes)
    assert "access_token" in joined  # public field name is reported
    # No value material leaks into notes
    assert "some-real-token" not in joined


def test_fail_legacy_env_key(var_tmp_dir):
    tree = make_tree(var_tmp_dir, env_lines=LEGACY_ENV)
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "env_no_legacy_keys" in failed


def test_legacy_env_empty_and_commented_ok(var_tmp_dir):
    tree = make_tree(var_tmp_dir, env_lines=GOOD_ENV)
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "env_no_legacy_keys" not in failed


def test_legacy_key_names_never_reported(var_tmp_dir):
    tree = make_tree(var_tmp_dir, env_lines=LEGACY_ENV)
    failed, notes = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    blob = " ".join(failed + notes)
    assert "CTRADER_OPENAPI_ACCESS_TOKEN" not in blob
    assert "some-real-token" not in blob


def test_fail_missing_config(var_tmp_dir):
    tree = make_tree(var_tmp_dir)
    failed, _ = preflight.run_checks(tree, str(tree / "nope.yaml"))
    assert "roster_config_exists" in failed


def test_fail_unparseable_config(var_tmp_dir):
    tree = make_tree(var_tmp_dir, config="key: [unclosed\n  - broken: :")
    failed, _ = preflight.run_checks(tree, str(tree / "demo-roster.yaml"))
    assert "roster_config_parses" in failed


def test_extract_config_path_from_execstart():
    sample = (
        "{ path=/home/ava-agent/projects/Ayumi/.venv/bin/python ; "
        "argv[]=/home/ava-agent/projects/Ayumi/.venv/bin/python -m run_wave5_paper_demo "
        "--config /home/ava-agent/services/ayumi-engine/config/engines/slot-a/demo-roster.yaml ; "
        "ignore_errors=no ; ... }"
    )
    assert preflight.extract_config_path(sample) == (
        "/home/ava-agent/services/ayumi-engine/config/engines/slot-a/demo-roster.yaml"
    )
    assert preflight.extract_config_path("--config=/x/y.yaml") == "/x/y.yaml"
    assert preflight.extract_config_path("no config here") is None
    assert preflight.extract_config_path("") is None


def test_main_exit_codes_and_output(var_tmp_dir, capsys, monkeypatch):
    monkeypatch.setattr(preflight, "unit_state", lambda unit: "active")
    tree = make_tree(var_tmp_dir)
    cfg = str(tree / "demo-roster.yaml")
    rc = preflight.main(["--live-tree", str(tree), "--config", cfg])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("PASS:")

    broken = make_tree(var_tmp_dir / "b", creds=None)
    cfgb = str(broken / "demo-roster.yaml")
    rc2 = preflight.main(["--live-tree", str(broken), "--config", cfgb])
    out2 = capsys.readouterr().out
    assert rc2 == 1
    assert out2.startswith(("FAIL:", "NOTE:"))
    assert "cred_store_exists" in out2


def test_help_works_without_reading_anything(capsys):
    # --help must not stat any tree or query systemd: pure argparse exit.
    with pytest.raises(SystemExit) as exc:
        preflight.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Roster restart preflight" in out
    assert "--live-tree" in out
