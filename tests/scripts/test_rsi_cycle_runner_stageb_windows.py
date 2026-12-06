"""Scoped tests (card 8a35e3d9): holdout-window reset + parameterization.

Spec rev 3 section 10.1: the 2026-04-01..2026-10-27 OOS is retired
(history-only); the new holdout starts 2026-10-28 with >= 1 week
purge/embargo after IS end; WINDOWS boundaries are env-parameterized.

HR5-scoped: exercises only the window surface of
scripts/rsi_cycle_runner_stageb.py -- no bars loaded, no walks run.
"""
import importlib.util
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

ENV_KEYS = ("RSI_IS_START", "RSI_IS_END", "RSI_OOS_START", "RSI_OOS_END")


def _load_runner(env=None):
    saved = {k: os.environ.pop(k, None) for k in ENV_KEYS}
    if env:
        os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(
            "stageb_runner_windows", REPO / "scripts" / "rsi_cycle_runner_stageb.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_retired_oos_no_longer_default():
    """The burnt 2026-04-01..2026-10-27 OOS must not be the default window."""
    R = _load_runner()
    oos_start, oos_end = R.WINDOWS["OOS"]
    assert oos_start != "2026-04-01"
    assert oos_end != "2026-10-27"


def test_default_windows_match_spec_rev3():
    R = _load_runner()
    assert R.WINDOWS["IS"] == ("2024-09-06", "2026-03-31")
    assert R.WINDOWS["OOS"][0] == "2026-10-28"
    expected_end = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    assert R.WINDOWS["OOS"][1] == expected_end


def test_no_leakage_is_end_before_holdout_start_minus_purge():
    """IS end < OOS start - purge gap (>= 1 week embargo, spec 10.1)."""
    R = _load_runner()
    is_end = datetime.strptime(R.WINDOWS["IS"][1], "%Y-%m-%d")
    oos_start = datetime.strptime(R.WINDOWS["OOS"][0], "%Y-%m-%d")
    assert is_end < oos_start - timedelta(days=7)


def test_env_overrides_parameterize_windows():
    R = _load_runner({
        "RSI_OOS_START": "2026-12-01", "RSI_OOS_END": "2027-01-15",
        "RSI_IS_END": "2026-11-15"})
    assert R.WINDOWS["OOS"] == ("2026-12-01", "2027-01-15")
    assert R.WINDOWS["IS"][1] == "2026-11-15"


def test_env_override_rejects_bad_date_format():
    with pytest.raises(ValueError):
        _load_runner({"RSI_OOS_START": "not-a-date"})


def test_floor_version_hash_unchanged():
    """floor_version_hash stays 2b08bd2e... -- the floor is window-independent.

    The pin was b237c56e... until the repo's fresh-history import renamed the
    Owner lane in the governing spec line ("Craig-owned config" ->
    "Owner-owned config", plus "only Craig sets them" -> "only Owner sets
    them").  The anchor hashes the whole source LINE, so that prose-only
    terminology rename moved the hash.  The governed VALUE is untouched:
    the floor still reads 1.5 (see the value assertion below).  Verified
    against history: b237c56e8bd9 is the hash of the pre-rename line at
    commit c9b1ccce, 2b08bd2e802e is the hash of the current line.
    """
    R = _load_runner()
    anchor = R._rr_floor_anchor()
    h = anchor["version_hash"]
    assert h.startswith("2b08bd2e"), f"floor hash moved: {h}"
    # The governed quantity itself never moved: the R:R floor is still 1.5.
    assert anchor["value"] == 1.5
