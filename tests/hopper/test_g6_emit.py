"""G6 tournament re-combiner tests (card a697eeb9; memo G-batch 2-G6 ACs 1-3).

Covers the emitter contract end to end on tmp-root fixtures:
  AC1  emitted grid+envelope pass runner.validate_entry and the
       symbol-consistency gate (wave9 '--symbol != grid symbol' class);
  AC2  candidate ids unique across symbols;
  AC3  byte-identical rerun from the pinned seed + pinned inputs.
AC4 (one grid through run_fanout end-to-end) is exercised by the builder
run, not here — these tests keep to the hermetic tmp-root surface.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
for _p in (str(REPO / "src"), str(REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.hopper import runner as hopper_runner  # noqa: E402
from forex_bot.hopper.generators import g6_tournament as g6  # noqa: E402


def _write_receipt(path: Path, wave_id: str, qualified_ids: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": "hopper_wave_receipt_v1",
                "wave_id": wave_id,
                "gates": {"ftmo_qualified": len(qualified_ids),
                          "ftmo_qualified_ids": qualified_ids},
            }
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.fixture()
def emit_root(tmp_path, monkeypatch):
    """Tmp repo root with pinned receipt/manifest fixtures and a data_dir."""
    root = tmp_path / "repo"
    (root / "data" / "exports" / "market_bars_deep").mkdir(parents=True)
    _write_receipt(
        root / "data" / "hopper-queue" / "receipts" / "t-dcrsi.json",
        "t-dcrsi",
        ["dc-rsi-m15-sb1-00", "dc-rsi-m15-sb1-01", "kz-trend-m5-wide20261103-06"],
    )
    _write_receipt(
        root / "data" / "hopper-queue" / "receipts" / "t-kzadx.json",
        "t-kzadx",
        ["kz-adx-m15-sb1-00", "kz-adx-m15-sb1-00"],  # duplicate id → deduped
    )
    manifest = root / "data" / "factory" / "g6_survivor_manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps({"survivors_by_family": {"dc-rsi": 1, "sq-vol": 3}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(g6, "REPO_ROOT", root)
    monkeypatch.setattr(hopper_runner, "_REPO_ROOT", root)
    return root


def _emit(root, symbol="EURUSD", **kw):
    defaults = dict(
        receipts_dir=root / "data" / "hopper-queue" / "receipts",
        manifest_path=root / "data" / "factory" / "g6_survivor_manifest.json",
        root=root,
    )
    defaults.update(kw)
    return g6.emit(symbol, **defaults)


# ---------------- standings recombination ----------------


def test_standings_recombine_receipts_and_manifest(emit_root):
    root = emit_root
    standings = g6.read_standings(
        root / "data" / "hopper-queue" / "receipts",
        root / "data" / "factory" / "g6_survivor_manifest.json",
    )
    assert standings["by_family"] == {"dc-rsi": 3, "kz-adx": 1, "sq-vol": 3}
    assert standings["unmatched"] == {"kz-trend-m5-wide20261103-06": 1}
    kinds = [s["kind"] for s in standings["sources"]]
    assert kinds == ["receipt", "receipt", "manifest"]
    assert all(len(s["sha256"]) == 64 for s in standings["sources"])


def test_manifest_unknown_family_fails_loud(emit_root):
    root = emit_root
    bad = root / "data" / "factory" / "bad_manifest.json"
    bad.write_text(json.dumps({"survivors_by_family": {"nope": 5}}), encoding="utf-8")
    with pytest.raises(g6.GridRejected, match="unknown family"):
        g6.read_standings(
            root / "data" / "hopper-queue" / "receipts", bad
        )


def test_missing_manifest_fails_loud(emit_root):
    root = emit_root
    with pytest.raises(g6.GridRejected, match="manifest not found"):
        g6.read_standings(
            root / "data" / "hopper-queue" / "receipts",
            root / "data" / "factory" / "absent.json",
        )


# ---------------- allocation ----------------


def test_allocation_largest_remainder():
    standings = {"dc-rsi": 3, "kz-adx": 1, "sq-vol": 3}
    assert g6.allocate(standings, 6) == {"dc-rsi": 3, "kz-adx": 1, "sq-vol": 2}
    assert g6.allocate(standings, 2) == {"dc-rsi": 1, "kz-adx": 0, "sq-vol": 1}
    assert sum(g6.allocate(standings, 7).values()) == 7


def test_allocation_excludes_zero_evidence_families():
    assert "sq-vol" not in g6.allocate({"dc-rsi": 4, "kz-adx": 2, "sq-vol": 0}, 6)
    with pytest.raises(ValueError, match="no survivor evidence"):
        g6.allocate({"dc-rsi": 0, "kz-adx": 0}, 5)


# ---------------- grid shape / AC2 ----------------


def test_grid_shape_bounds_and_admission(emit_root):
    grid = g6.build_grid("EURUSD", 20261117, 6, g6.read_standings(
        emit_root / "data" / "hopper-queue" / "receipts",
        emit_root / "data" / "factory" / "g6_survivor_manifest.json",
    ))
    assert grid["symbol"] == "EURUSD"
    assert grid["version"] == "g6_tournament_seed20261117"
    assert grid["grid_math"]["candidate_count"] == len(grid["candidates"]) == 6
    assert grid["grid_math"]["walk_forward_windows"] == g6.catalogs()["WF_WINDOWS"]
    assert "admission_rules" in grid
    ids = [c["candidate_id"] for c in grid["candidates"]]
    assert len(set(ids)) == 6
    for c in grid["candidates"]:
        # g6 id namespace embeds the symbol (AC2), even for the sampled params axis
        assert f"-{grid['symbol'].lower()}-g620261117-" in c["candidate_id"]
        assert c["timeframe"] in ("M15", "M5")
        assert c["admission"]["min_bars"] == g6.catalogs()["ADMISSION_MIN_BARS"][c["timeframe"]]
        assert c["admission"]["source_card"] == g6.catalogs()["ADMISSION_SOURCE_CARD"]
        axis = next(iter(c["params"]))
        lo, hi = g6.random_search().RANDOM_AXES[axis]
        assert lo <= c["params"][axis] <= hi


def test_candidate_ids_unique_across_symbols(emit_root):
    standings = g6.read_standings(
        emit_root / "data" / "hopper-queue" / "receipts",
        emit_root / "data" / "factory" / "g6_survivor_manifest.json",
    )
    eurusd = g6.build_grid("EURUSD", 20261117, 6, standings)
    usdjpy = g6.build_grid("USDJPY", 20261117, 6, standings)
    e_ids = {c["candidate_id"] for c in eurusd["candidates"]}
    u_ids = {c["candidate_id"] for c in usdjpy["candidates"]}
    assert e_ids and u_ids
    assert e_ids.isdisjoint(u_ids)  # AC2: unique across symbols
    assert all("-eurusd-" in i for i in e_ids)
    assert all("-usdjpy-" in i for i in u_ids)


def test_sample_space_exhaustion_fails_loud(emit_root):
    standings = g6.read_standings(
        emit_root / "data" / "hopper-queue" / "receipts",
        emit_root / "data" / "factory" / "g6_survivor_manifest.json",
    )
    grid = g6.catalogs()["FAMILY_GRIDS_WAVE5"]["donchian_rsi_grid_v5"]
    with pytest.raises(ValueError, match="space exhausted"):
        g6.sample_family_candidates("donchian_rsi_grid_v5", grid, "EURUSD", 10_000, 1)


# ---------------- AC3 byte identity ----------------


def test_byte_identical_rerun_from_pinned_seed(emit_root):
    root = emit_root
    grid_out = root / "out" / "grid.json"
    envelope_out = root / "out" / "envelope.json"
    first = _emit(root, grid_out=grid_out, envelope_out=envelope_out)
    grid_bytes = grid_out.read_bytes()
    envelope_bytes = envelope_out.read_bytes()
    second = _emit(root, grid_out=grid_out, envelope_out=envelope_out)
    assert grid_out.read_bytes() == grid_bytes  # AC3: byte-identical rerun
    assert envelope_out.read_bytes() == envelope_bytes
    ea = json.loads(envelope_bytes)
    assert "created_at" not in ea  # envelope deterministic (no wall-clock)
    assert ea["grid"] == {"path": str(grid_out.relative_to(root))}
    assert first["candidate_count"] == second["candidate_count"]


def test_rerun_changes_with_input_digest_not_just_seed(emit_root):
    root = emit_root
    first = _emit(root, grid_out=root / "g1.json")
    manifest = root / "data" / "factory" / "g6_survivor_manifest.json"
    manifest.write_text(json.dumps({"survivors_by_family": {"dc-rsi": 2, "sq-vol": 3}}),
                        encoding="utf-8")
    second = _emit(root, grid_out=root / "g2.json")
    assert (root / "g1.json").read_bytes() != (root / "g2.json").read_bytes()
    assert first["family_allocation"] != second["family_allocation"]


# ---------------- AC1 validate_entry + symbol consistency ----------------


def test_emitted_envelope_passes_validate_entry(emit_root):
    root = emit_root
    rep = _emit(
        root,
        grid_out=root / "data" / "hopper-queue" / "grids" / "g6_grid.json",
        envelope_out=root / "data" / "hopper-queue" / "pending" / "g6-tournament-eurusd-seed20261117.json",
    )
    envelope = json.loads(Path(rep["envelope_path"]).read_text())
    grid = json.loads(Path(rep["grid_path"]).read_text())
    assert hopper_runner.validate_entry(envelope) is None  # AC1
    assert envelope["symbol"] == grid["symbol"] == "EURUSD"
    assert envelope["wave_id"] == rep["wave_id"]


def test_validate_emission_clean_on_real_grid(emit_root):
    root = emit_root
    rep = _emit(root, grid_out=root / "g.json")
    grid = json.loads(Path(rep["grid_path"]).read_text())
    envelope = g6.build_envelope("EURUSD", 20261117, "g.json", data_dir="data/exports/market_bars_deep")
    fanout = g6.run_fanout()  # shipped authority for symbol resolution
    assert g6.validate_emission(grid, envelope, fanout=fanout) == []
    assert fanout.resolve_symbol(grid) == "EURUSD"


def test_symbol_mismatch_rejected_wave9_class(emit_root):
    """Regression: the wave9 '--symbol != grid symbol' failure class must
    be caught pre-write by the emission gate (envelope vs grid symbols)."""
    grid = g6.build_grid("EURUSD", 20261117, 6, g6.read_standings(
        emit_root / "data" / "hopper-queue" / "receipts",
        emit_root / "data" / "factory" / "g6_survivor_manifest.json",
    ))
    envelope = g6.build_envelope("GBPUSD", 20261117, "g.json")
    errors = g6.validate_emission(grid, envelope, fanout=g6.run_fanout())
    assert any("symbol mismatch" in e and "EURUSD" in e and "GBPUSD" in e for e in errors)


def test_unknown_symbol_rejected_pre_write(emit_root):
    with pytest.raises(g6.GridRejected, match="not known to run_fanout"):
        _emit(emit_root, symbol="FAKEUSD", grid_out=emit_root / "g.json")


def test_bad_data_dir_rejected_pre_write(emit_root):
    with pytest.raises(g6.GridRejected, match="data_dir"):
        _emit(emit_root, grid_out=emit_root / "g.json", data_dir="data/exports/nope")


def test_rejected_emission_leaves_no_grid_file(emit_root):
    root = emit_root
    target = root / "data" / "hopper-queue" / "grids" / "g6_grid.json"
    with pytest.raises(g6.GridRejected):
        _emit(root, symbol="FAKEUSD", grid_out=target)
    assert not target.exists()  # pre-write gate: rejected emission writes nothing
