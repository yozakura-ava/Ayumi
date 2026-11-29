"""Scoped tests: Owner ruling (b) - R:R floor evaluated on the CAPTURABLE reading.

DELEG-REF: eb5a981e-01b1-49a2-9414-e12cb2926513
Covers: floor-anchor re-hash on the edited S5.3 line, spec gate-reading wording,
and that the runner module imports with the capturable gate wired.
"""
import hashlib
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

OLD_FLOOR_HASH = "533a74296b21641fb54234bb96db8295c75acc7e560fb3666314f3e093e90c1b"


def test_spec_s53_states_capturable_gate_reading():
    spec = (REPO / "docs/specs/ayumi-rsi-v1-stage-b-draft.md").read_text()
    assert "floor starts at 1.5" in spec  # Owner-owned value untouched (K7)
    assert "only Owner sets them" in spec  # K7 authority text intact
    normative = [ln for ln in spec.splitlines() if "floor starts at" in ln][0]
    assert "capturable_reward_rr" in normative
    assert "NOT the offered/bar-extreme MFE" in normative
    assert "context only" in normative


def test_floor_anchor_rehashes_on_edited_line():
    import rsi_cycle_runner_stageb as m
    anchor = m._rr_floor_anchor()
    assert anchor["value"] == m.RR_FLOOR == 1.5
    assert "floor starts at" in anchor["source_line"]
    assert "capturable_reward_rr" in anchor["source_line"]
    # hash re-anchored: CHANGED vs the pre-edit anchor
    assert anchor["version_hash"] != OLD_FLOOR_HASH
    assert anchor["version_hash"] == hashlib.sha256(
        anchor["source_line"].encode()).hexdigest()


def test_rr_ok_uses_capturable_not_offered():
    import rsi_cycle_runner_stageb as m
    src = (REPO / "scripts/rsi_cycle_runner_stageb.py").read_text()
    # the gate line must read capturable_rr, not the offered MFE reading
    assert "rr_ok = capturable_rr is not None and capturable_rr >= RR_FLOOR" in src
    assert "rr_ok = rr is not None and rr >= RR_FLOOR" not in src
    # Rin rework: fail reason must interpolate capturable_rr first
    assert 'reasons.append(f"capturable R:R {capturable_rr} < floor {RR_FLOOR} (offered MFE {rr}, context only)")' in src
    # offered reading still reported as context in the artifact block
    assert '"expected_rr": rr, "expected_rr_n": mfe_n,' in src


def test_proposal_space_exit_geometry_present_default_off():
    src = (REPO / "scripts/rsi_cycle_runner_stageb.py").read_text()
    assert 'tp1_r = diff.get("tp1_r")' in src
    assert "DEFAULT GEOMETRY UNCHANGED" in src