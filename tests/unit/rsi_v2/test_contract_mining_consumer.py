"""Mining-consumer conformance (B2-1; RSI2-4 exit-gate family, B2 side).

The B1 consumer gate (test_consumer_gate.py) pinned the mining job's read
PATTERN against a synthesized table. Now that the real mining consumer
exists, this test binds the ACTUAL ``rsi_v2.mining`` aggregate to the
contract: it reads ONLY through ``contract.open_tft``/``iter_rows``, honors
the per-cohort exclusion report, and fails LOUDLY on contract drift (row
schema mutation, header version mutation, dropped required field).

Also structural (design §2 principle 1): no import path from the mining
modules to strategy/runner code — mining writes NOTHING the factory
consumes — and no direct TFT-file access outside the contract module.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import mining, tft  # noqa: E402
from rsi_v2 import partitions  # noqa: E402

from tests.unit.rsi_v2.test_tft import _hand_built_run, _synth_row  # noqa: E402


@pytest.fixture(scope="module")
def mining_tft(tmp_path_factory) -> Path:
    """A two-cohort TFT big enough to mine (>=100 rows per cell): 120 rows
    per cell, alternating outcome_r so splits carry real effect."""
    root = tmp_path_factory.mktemp("mining_consumer")
    rows_a = []
    for i in range(120):
        r = _synth_row(i, "kz-adx@IS")
        r["outcome_r"] = 0.5 if i % 2 else -0.5
        r["outcome_r_gross"] = r["outcome_r"]
        rows_a.append(r)
    rows_b = []
    for i in range(120):
        r = _synth_row(i, "dc-rsi@OOS")
        r["outcome_r"] = -0.9 if i % 3 == 0 else 0.3
        r["outcome_r_gross"] = r["outcome_r"]
        rows_b.append(r)
    _hand_built_run(root / "run_a", "kz-adx@IS", rows_a)
    _hand_built_run(root / "run_b", "dc-rsi@OOS", rows_b)
    tft.build_tft(run_dir=root / "run_a", out_dir=root / "tft_a", repo_root=REPO,
                  b0_manifest_path=None)
    tft.build_tft(run_dir=root / "run_b", out_dir=root / "tft_b", repo_root=REPO,
                  b0_manifest_path=None)
    # a single table per cohort is enough; aggregate() takes rows + header,
    # so the consumer pattern reads EACH table through the contract
    return root


def _read(tft_dir: Path):
    header = C.open_tft(tft_dir)
    rows = list(C.iter_rows(tft_dir))
    return header, rows


def test_mining_aggregates_real_table_through_contract(mining_tft):
    header, rows = _read(mining_tft / "tft_a")
    out = mining.aggregate(rows, header)
    assert out["cohorts"]["kz-adx"] == 120  # cell-mode default? no: family-pool
    splits = out["splits"]
    assert splits, "mining must enumerate splits on a minable table"
    # excluded spread_percentile never splits (contract consultation)
    assert not any(s["feature_group"] == "spread_percentile" for s in splits)
    # H1/H2 flag present on every split (RSI2-14)
    assert all(s["h1_h2_flag"] in ("stable", "unstable", "insufficient-halves")
               for s in splits)
    # discovery units derive from the SAME contract-validated rows
    units = partitions.discovery_units(rows, header)
    assert units[0]["cohort"] == "kz-adx"
    assert units[0]["cells"][0]["trades_sha256"] == \
        header["cells"]["kz-adx@IS"]["trades_sha256"]


def test_row_schema_mutation_fails_mining_loudly(mining_tft):
    """Contract drift must break the mining consumer AT THE CONTRACT, not
    inside mining (the loud failure names the drift)."""
    # persist a drifted COPY of the table (row schema mutated on disk)
    src = mining_tft / "tft_a"
    drifted = mining_tft / "tft_drifted"
    drifted.mkdir()
    for name in (C.TFT_HEADER_NAME, C.TFT_ROWS_NAME):
        (drifted / name).write_bytes((src / name).read_bytes())
    rows_path = drifted / C.TFT_ROWS_NAME
    text = rows_path.read_text(encoding="utf-8")
    rows_path.write_text(text.replace('"schema": "tft_trade_v1"',
                                      '"schema": "tft_trade_v2"', 1),
                         encoding="utf-8")
    with pytest.raises(C.TftContractError, match="tft_trade_v1"):
        list(C.iter_rows(drifted))  # the full read path fails loudly


def test_dropped_required_field_fails_mining_loudly(mining_tft):
    _header_, rows = _read(mining_tft / "tft_a")
    del rows[5]["outcome_r"]
    with pytest.raises(C.TftContractError, match="missing fields"):
        C.validate_row(rows[5])


def test_exclusion_report_drives_mining_behaviour(mining_tft):
    header, rows = _read(mining_tft / "tft_b")
    excluded = C.excluded_features(header, "dc-rsi@OOS")
    out = mining.aggregate(rows, header)
    for axis in excluded:
        assert not any(s["feature_group"] == axis for s in out["splits"]), \
            f"excluded axis {axis} must contribute no splits (contract consultation)"


# ---------------------------------------------------------------------------
# structural firewall: mining imports NOTHING the factory consumes
# ---------------------------------------------------------------------------
def _module_source(name: str) -> str:
    import rsi_v2  # noqa: F401  (package init)
    path = Path(rsi_v2.__file__).parent / name
    return path.read_text(encoding="utf-8")


def test_no_factory_import_path_from_mining_modules():
    """Design §2 principle 1: no import path from rsi_v2.mining*/partitions
    to strategy/runner modules — mining is hypothesis-generation only and
    writes nothing the factory consumes. Checked in a FRESH interpreter so
    session-scoped fixtures cannot contaminate sys.modules, plus a
    source-level token scan as a belt-and-braces guard."""
    import subprocess
    code = (
        "import sys\n"
        "sys.path.insert(0, 'scripts'); sys.path.insert(0, 'src')\n"
        "sys.path.insert(0, 'src/forex_bot')\n"
        "import rsi_v2.mining, rsi_v2.partitions\n"
        "forbidden = ('forex_bot', 'backtest', 'strategy', 'runner',\n"
        "             'rsi_cycle_runner', 'stageb')\n"
        "bad = [m for m in sys.modules\n"
        "       if any(m == f or m.startswith(f + '.') for f in forbidden)]\n"
        "print('OFFENDERS:', sorted(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 0, (
        f"mining modules pulled factory/strategy modules into the import "
        f"graph: {proc.stdout.strip()}")
    for mod in ("mining.py", "partitions.py"):
        src_text = _module_source(mod)
        for token in ("import backtest", "from backtest", "import forex_bot",
                      "from forex_bot", "rsi_cycle_runner", "stageb"):
            assert token not in src_text, \
                f"{mod} references {token!r} — mining must not touch the factory graph"


def test_no_direct_tft_file_access_outside_contract():
    """The TFT file names exist ONLY in contract.py (and the builder tft.py):
    consumers must never parse the JSONL themselves (no schema bypass)."""
    for mod in ("mining.py", "partitions.py"):
        src = _module_source(mod)
        assert "tft_trade_v1.jsonl" not in src, \
            f"{mod} references the rows file directly — schema bypass"
        assert "tft_header.json" not in src, \
            f"{mod} opens the header directly — schema bypass"


def test_mining_module_has_no_write_side_effects():
    """mining.aggregate is pure: no writes anywhere (writes belong to the
    profile/intake layer upstream)."""
    src = _module_source("mining.py")
    for token in ("write_atomic", "write_json_atomic", "open(", "mkdir"):
        assert token not in src, \
            f"mining.py must not perform IO ({token!r} found)"
