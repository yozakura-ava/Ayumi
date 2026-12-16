"""Card 5f62d261 regression tests — the stageb import/window-guard defect.

The defect (2026-12-16T1241Z run): ``gate_cycle_open`` imported
``rsi_cycle_runner_stageb`` (WINDOWS bind at import from the RSI_* envs,
default OOS = the active holdout), so the later env pin in the baseline
gate was a no-op and the four OOS anchor cells replayed over the holdout.

Design items under test:
(a) ``gate_cycle_open`` must NOT pull ``rsi_cycle_runner_stageb`` into
    ``sys.modules``, and the pin-then-import path must resolve OOS to the
    manifest window 2026-04-01..2026-10-27;
(b) the fail-closed guard in ``anchor_regression.run`` must refuse with a
    named error, BEFORE any bar is replayed, when the imported module's
    WINDOWS differ from the manifest anchors.

Fresh-interpreter semantics are proven with subprocesses (WINDOWS binds at
import; one pin per interpreter).
"""

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"
MANIFEST_PATH = REPO / "data" / "rsi" / "v2-anchor-set.json"

MANIFEST_OOS = ("2026-04-01", "2026-10-27")
MANIFEST_IS = ("2024-09-06", "2026-03-31")


def _manifest_anchors() -> dict[str, tuple[str, str, int]]:
    from rsi_v2.anchor_regression import load_recorded_from_manifest
    recorded = load_recorded_from_manifest(MANIFEST_PATH)
    assert recorded is not None, "v2 anchor manifest must be loadable"
    return recorded["anchors"]


def _run_fresh(code: str) -> subprocess.CompletedProcess:
    # Fresh-interpreter semantics: the rsi_v2 conftest pins synthetic
    # RSI_* envs for the pytest process; a real cycle interpreter starts
    # without them, so strip them from the child environment.
    env = {k: v for k, v in __import__("os").environ.items()
           if k not in ("RSI_IS_START", "RSI_IS_END",
                        "RSI_OOS_START", "RSI_OOS_END")}
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO), capture_output=True, text=True, timeout=120, env=env)


def test_gate_cycle_open_does_not_import_stageb_and_pin_resolves_oos():
    """Design (a) + (c) path 1, fresh interpreter: gate first, then the
    baseline-gate pin+import resolves OOS to the manifest window — and the
    gate itself left no stageb module behind."""
    code = f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(SCRIPTS)!r})
from rsi_v2.anchor_set import gate_cycle_open
from rsi_v2.anchor_regression import load_recorded_from_manifest

manifest, current = gate_cycle_open(Path({str(MANIFEST_PATH)!r}))
assert 'rsi_cycle_runner_stageb' not in sys.modules, (
    'gate_cycle_open imported the replay module (card 5f62d261 design a)')

anchors = load_recorded_from_manifest(Path({str(MANIFEST_PATH)!r}))['anchors']

from rsi_v2 import emission
emission.pin_windows_from_anchors(anchors)
stageb = emission.get_stageb()
windows = {{w: tuple(v) for w, v in stageb.WINDOWS.items()}}
assert windows['OOS'] == {MANIFEST_OOS!r}, windows
assert windows['IS'] == {MANIFEST_IS!r}, windows
print('OK')
"""
    proc = _run_fresh(code)
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_wrong_stageb_windows_trip_guard_before_any_replay():
    """Design (b) + (c) path 2, fresh interpreter simulating the defect: a
    stageb module imported under the WRONG (holdout-default) windows, then
    anchor_regression.run — the guard must refuse with a named error
    before the market source (hence any bar) is ever constructed."""
    code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(SCRIPTS)!r})

# Simulate the defect path: the replay module gets imported FIRST, with
# its default (holdout) windows — as the old gate_cycle_open did.
import rsi_cycle_runner_stageb  # noqa: F401

from rsi_v2 import anchor_regression as AR

def _explode_factory():
    raise AssertionError('REPLAY REACHED: market source constructed '
                         'despite the window guard')

try:
    AR.run(Path('runs/unit-window-guard-should-not-exist'),
           market_factory=_explode_factory,
           anchor_manifest_path=Path({str(MANIFEST_PATH)!r}))
except AR.AnchorWindowGuardError as exc:
    msg = str(exc)
    assert 'card 5f62d261' in msg, msg
    assert {MANIFEST_OOS[0]!r} in msg and {MANIFEST_OOS[1]!r} in msg, msg
    print('GUARD TRIPPED')
    sys.exit(0)
print('GUARD DID NOT TRIP')
sys.exit(3)
"""
    proc = _run_fresh(code)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "GUARD TRIPPED" in proc.stdout


def test_guard_is_named_error_with_both_bounds_both_windows():
    """Direct unit check of the guard's named-error surface (no DB, no
    replay): mismatch names both windows with both bounds."""
    from rsi_v2.anchor_regression import AnchorWindowGuardError, \
        assert_stageb_windows_match_anchors

    anchors = {("IS" if i % 2 == 0 else "OOS"):
               (MANIFEST_IS if i % 2 == 0 else MANIFEST_OOS) + (60000,)
               for i in range(2)}

    class _FakeStageb:
        WINDOWS = {"IS": MANIFEST_IS, "OOS": ("2026-10-28", "2026-12-15")}

    try:
        assert_stageb_windows_match_anchors(_FakeStageb(), anchors)
    except AnchorWindowGuardError as exc:
        msg = str(exc)
        for token in ("IS", "OOS", MANIFEST_IS[0], MANIFEST_IS[1],
                      MANIFEST_OOS[0], MANIFEST_OOS[1],
                      "2026-10-28", "2026-12-15"):
            assert token in msg, (token, msg)
    else:
        raise AssertionError("guard did not trip on an OOS mismatch")

    # Matching windows pass silently.
    class _FakeStagebOk:
        WINDOWS = {"IS": MANIFEST_IS, "OOS": MANIFEST_OOS}

    assert_stageb_windows_match_anchors(_FakeStagebOk(), anchors)


def test_live_geometry_matches_stageb_source_without_import():
    """Design (a) companion: live_geometry() reads the same literal values
    the module defines, in this interpreter, without the import path the
    old implementation used."""
    code = f"""
import sys
sys.path.insert(0, {str(SCRIPTS)!r})
from rsi_v2.anchor_set import live_geometry
geo = live_geometry()
assert geo == {{'target_floor_on': True, 'rr_floor': 1.5,
               'stop_rule': 'clamp(1.5 * ATR14, 10, 30) pips'}}, geo
# The module itself, imported AFTER live_geometry, agrees.
import rsi_cycle_runner_stageb as stageb
assert geo['rr_floor'] == float(stageb.RR_FLOOR)
assert geo['target_floor_on'] == bool(stageb.TARGET_FLOOR_ON)
assert geo['stop_rule'] == str(stageb.STOP_RULE_NAME)
print('OK')
"""
    proc = _run_fresh(code)
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout
