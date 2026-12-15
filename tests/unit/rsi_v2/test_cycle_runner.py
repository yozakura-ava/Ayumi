"""B6-1 v2 cycle runner core tests (card 217e0657, DELEG-REF).

Durable monotonically-increasing cycle numbering (append-only ledger, no
overwrites/reuse), the meta_test_records feed mapping (B3 ledger verdicts →
RSI2-9 survival endpoint; records source = this runner per Rin 22edd02c r1
adjudication 2), MINE→FILTER→SCORECARD composition through injectable step
fakes (production wires mine.main / convert.run_cycle), scorecard
composition through the LANDED B5 pure builders (scorecard.py untouched —
the emitted artifact's scorecard_id must recompute with the landed scorer),
header-only wall-clock determinism, and the anti-average divergent-probe
requirement (an undeclared probe refuses the cycle).
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import anchor_set as AS  # noqa: E402
from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import cycle_runner as CR  # noqa: E402
from rsi_v2 import scorecard as SC  # noqa: E402

NOW = datetime(2025, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
CYCLE_ID = "2025-06-01"


def _stub_gate(path, prior_hash=None):
    """Gate stub for runner-core tests (the real gate is exercised in the
    m2 guard tests below)."""
    return ({"governance": {"authority": "stub"}}, "stub-anchor-sha")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
def _synth_tft(tmp_path: Path, cells: list[str]) -> Path:
    """A minimal valid tft_trade_v1 table dir (header + empty rows file)."""
    tft_dir = tmp_path / "tft"
    tft_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "schema": C.HEADER_SCHEMA, "tft_schema": C.TFT_SCHEMA,
        "coverage": {c: {} for c in cells}, "provenance_notes": {},
        "cells": {c: {"trades_sha256": "sha", "gate_source": "g"}
                  for c in cells},
        "excluded_features": {c: ["spread_percentile"] for c in cells},
    }
    (tft_dir / C.TFT_HEADER_NAME).write_text(
        json.dumps(header, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (tft_dir / C.TFT_ROWS_NAME).write_text("", encoding="utf-8")
    A.write_checksum_sidecar(tft_dir / C.TFT_HEADER_NAME)
    A.write_checksum_sidecar(tft_dir / C.TFT_ROWS_NAME)
    return tft_dir


def _ledger_row(hyp: str, verdict: str, *, cycle_id: str = CYCLE_ID,
                source_class: str = "MINED") -> dict:
    return {
        "schema": "ayumi-conversion-ledger-row-v1",
        "cycle_id": cycle_id,
        "run_id": f"{cycle_id}-n001",
        "ledger_row_id": f"row-{hyp}",
        "hypothesis_id": hyp,
        "source_class": source_class,
        "verdict": verdict,
    }


class _FakeSteps:
    """Injectable MINE/B3 fakes: the fake convert writes real-shaped ledger
    rows (via conversion_ledger.append_row) + a run summary shaped like
    convert.run_cycle's; the fake mine prints mine.py's JSON summary shape."""

    def __init__(self, tmp_path: Path, rows_spec: list[tuple[str, str, str]]):
        self.rows_spec = rows_spec  # (hypothesis_id, verdict, source_class)
        self.tmp_path = tmp_path
        self.calls: list[dict] = []

    def mine(self, argv: list[str]) -> int:
        self.calls.append({"step": "mine", "argv": argv})
        out_dir = Path(argv[argv.index("--out-dir") + 1])
        profile = out_dir / "profile-0001" / "profile.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text("{}\n", encoding="utf-8")
        print(json.dumps({
            "batch_id": "batch-fake-0001", "profile": str(profile),
            "splits_enumerated": 12, "calibration_passing": 1,
            "quarantined": 11, "registry": argv[argv.index("--registry") + 1],
            "homogeneous_corpse": False,
        }, sort_keys=True))
        return 0

    def convert(self, *, ledger_path, run_summary_target=None, **kwargs):
        self.calls.append({"step": "convert", "cycle_id": kwargs["cycle_id"],
                           "run_id": kwargs["run_id"]})
        from rsi_v2 import conversion_ledger as CL
        for hyp, verdict, source_class in self.rows_spec:
            CL.append_row(Path(ledger_path),
                          _ledger_row(hyp, verdict,
                                      cycle_id=kwargs["cycle_id"],
                                      source_class=source_class))
        return {
            "run_id": kwargs["run_id"], "cycle_id": kwargs["cycle_id"],
            "code_commit": kwargs.get("code_commit"),
            "no_eligible_hypotheses": not self.rows_spec,
            "attempts": sum(1 for _, v, _ in self.rows_spec
                            if v in ("CONVERTED", "NOT-CONVERTED")),
            "converted": sum(1 for _, v, _ in self.rows_spec
                             if v == "CONVERTED"),
            "not_converted": sum(1 for _, v, _ in self.rows_spec
                                 if v == "NOT-CONVERTED"),
            "inert": sum(1 for _, v, _ in self.rows_spec if v == "INERT"),
            "halted": sum(1 for _, v, _ in self.rows_spec if v == "HALT"),
            "mortality": None, "clause_failure_histogram": {},
            "cycle_blocked": False, "halt_reason": None, "refusals": [],
            "hypotheses": [{"hypothesis_id": h}
                           for h, _, _ in self.rows_spec],
            "evaluation_reads": sum(1 for _, v, _ in self.rows_spec
                                    if v in ("CONVERTED", "NOT-CONVERTED")),
            "ledger_path": str(ledger_path),
        }


# ---------------------------------------------------------------------------
# durable numbering
# ---------------------------------------------------------------------------
def test_next_cycle_number_empty_is_one():
    assert CR.next_cycle_number([]) == 1


def test_next_cycle_number_ignores_marker_rows_and_counts_cycles():
    rows = [{"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": "cycle-open-blocked",
             "reason": "missing-manifest"},
            {"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
             "cycle_number": 1}]
    assert CR.next_cycle_number(rows) == 2


def test_duplicate_cycle_number_refuses_overwrite():
    rows = [{"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
             "cycle_number": 1},
            {"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
             "cycle_number": 1}]
    with pytest.raises(CR.CycleRunnerError, match="duplicate cycle_number"):
        CR.next_cycle_number(rows)


def test_read_ledger_rejects_foreign_schema(tmp_path):
    p = tmp_path / "ledger.jsonl"
    p.write_text(json.dumps({"schema": "some-other-schema"}) + "\n",
                 encoding="utf-8")
    with pytest.raises(CR.CycleRunnerError, match="foreign row schema"):
        CR.read_ledger(p)


def test_row_id_excludes_wall_clock_headers(tmp_path):
    base = {"schema": CR.CYCLE_LEDGER_SCHEMA, "kind": CR.KIND_CYCLE,
            "cycle_number": 1, "cycle_id": CYCLE_ID}
    a = CR.build_cycle_row(
        cycle_number=1, cycle_id=CYCLE_ID, run_id=f"{CYCLE_ID}-n001",
        code_commit="c0ffee", probe_what="w", probe_why="w",
        mining_summary={}, conversion_summary={}, meta_records_count=0,
        scorecard={"scorecard_id": "x", "scorecard_ref": "y"},
        scorecard_sha256="sha", scorecard_path=tmp_path / "s.json",
        now=NOW)
    b = CR.build_cycle_row(
        cycle_number=1, cycle_id=CYCLE_ID, run_id=f"{CYCLE_ID}-n001",
        code_commit="c0ffee", probe_what="w", probe_why="w",
        mining_summary={}, conversion_summary={}, meta_records_count=0,
        scorecard={"scorecard_id": "x", "scorecard_ref": "y"},
        scorecard_sha256="sha", scorecard_path=tmp_path / "s.json",
        now=datetime(2025, 6, 2, 10, 0, 0, tzinfo=timezone.utc))
    assert a["row_id"] == b["row_id"]  # identical inputs, different clock
    assert base  # (shape guard)


# ---------------------------------------------------------------------------
# meta_test_records feed
# ---------------------------------------------------------------------------
def test_meta_records_mapping_full_verdict_set():
    rows = [_ledger_row("h1", "CONVERTED"),
            _ledger_row("h2", "NOT-CONVERTED", source_class="ADVERSARIAL"),
            _ledger_row("h3", "INERT"),
            _ledger_row("h4", "HALT", source_class="OWNER")]
    recs = CR.meta_test_records_from_ledger(rows, cycle_id=CYCLE_ID)
    assert recs == [
        {"hypothesis_id": "h1", "source_class": "MINED",
         "tested": True, "survived": True},
        {"hypothesis_id": "h2", "source_class": "ADVERSARIAL",
         "tested": True, "survived": False},
        {"hypothesis_id": "h3", "source_class": "MINED",
         "tested": False, "survived": None},
        {"hypothesis_id": "h4", "source_class": "OWNER",
         "tested": False, "survived": None},
    ]


def test_meta_records_filter_foreign_cycle():
    rows = [_ledger_row("h1", "CONVERTED", cycle_id="9999-01-01"),
            _ledger_row("h2", "INERT")]
    assert CR.meta_test_records_from_ledger(
        rows, cycle_id=CYCLE_ID) == [
            {"hypothesis_id": "h2", "source_class": "MINED",
             "tested": False, "survived": None}]


def test_meta_records_reject_unknown_verdict():
    rows = [_ledger_row("hx", "WAT")]
    with pytest.raises(CR.CycleRunnerError, match="unknown verdict"):
        CR.meta_test_records_from_ledger(rows, cycle_id=CYCLE_ID)


# ---------------------------------------------------------------------------
# composition through the landed builders
# ---------------------------------------------------------------------------
def _run_one_cycle(tmp_path, steps, *, cycle_id=CYCLE_ID, ledger=None):
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(out_dir, ["fam@IS", "fam@OOS"])  # co-located (rel refs)
    return CR.run_cycle(
        cycle_id=cycle_id, tft_dir=tft, backlog_dir=tmp_path / "backlog",
        out_dir=out_dir, probe_what="seasonal calendar lens",
        probe_why="LLM prior undersamples calendar regimes",
        cycle_ledger_path=ledger or (tmp_path / "cycle-ledger.jsonl"),
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",  # co-located (rel refs)
        findings_store_path=tmp_path / "findings-v2.jsonl",
        v1_path=tmp_path / "findings-v1.json",
        mine_fn=steps.mine, convert_fn=steps.convert, gate_fn=_stub_gate,
        now=NOW, code_commit="c0ffee00")


def test_run_cycle_composes_scorecard_with_real_records(tmp_path):
    steps = _FakeSteps(tmp_path, [("h1", "CONVERTED", "MINED"),
                                  ("h2", "NOT-CONVERTED", "ADVERSARIAL"),
                                  ("h3", "INERT", "MINED")])
    result = _run_one_cycle(tmp_path, steps)
    assert result["cycle_number"] == 1
    assert result["run_id"] == f"{CYCLE_ID}-n001"  # deterministic run id
    card_path = Path(result["scorecard_path"])
    assert card_path.exists()
    card = json.loads(card_path.read_text(encoding="utf-8"))
    assert card["schema"] == SC.SCORECARD_SCHEMA
    # the artifact's id must recompute with the LANDED scorer
    assert card["scorecard_id"] == SC.scorecard_id(card)
    # real records feed: arms populated from this cycle's ledger rows
    meta = card["meta_test"]
    assert meta["status"] == "ok"
    assert meta["arms"]["mined"]["hypotheses"] == 2
    assert meta["arms"]["mined"]["tested"] == 1
    assert meta["arms"]["mined"]["survived"] == 1
    assert meta["arms"]["prior"]["hypotheses"] == 1
    assert meta["arms"]["prior"]["tested"] == 1
    assert meta["arms"]["prior"]["survived"] == 0
    assert meta["decision"]["cycle_number"] == 1
    assert meta["decision"]["status"] == "pending"  # N=3 not reached
    # anti-average probe recorded on the durable ledger row
    row = result["ledger_row"]
    assert row["divergent_probe"] == {
        "what": "seasonal calendar lens",
        "why": "LLM prior undersamples calendar regimes"}
    assert row["scorecard"]["id"] == card["scorecard_id"]
    # feed-quality provenance (R2 amendment 2): ledger row AND scorecard
    assert row["feed_quality"]["status"] == "ok"
    assert card["feed_quality"] == row["feed_quality"]
    assert card["feed_quality"]["mode"] == "cycle-close-integrity"
    # steps ran in order: mine before convert
    assert [c["step"] for c in steps.calls] == ["mine", "convert"]


def test_second_cycle_increments_durable_ordinal(tmp_path):
    ledger = tmp_path / "cycle-ledger.jsonl"
    steps = _FakeSteps(tmp_path, [])
    _run_one_cycle(tmp_path, steps, ledger=ledger)
    second = _run_one_cycle(tmp_path, steps, cycle_id="2025-06-02",
                            ledger=ledger)
    assert second["cycle_number"] == 2
    rows = CR.read_ledger(ledger)
    assert [r["cycle_number"] for r in CR.cycle_rows(rows)] == [1, 2]


def test_undeclared_divergent_probe_refuses(tmp_path):
    steps = _FakeSteps(tmp_path, [])
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(tmp_path, ["fam@IS"])
    with pytest.raises(CR.CycleRunnerError, match="anti-average"):
        CR.run_cycle(
            cycle_id=CYCLE_ID, tft_dir=tft, backlog_dir=tmp_path / "backlog",
            out_dir=out_dir, probe_what="", probe_why="",
            cycle_ledger_path=tmp_path / "cycle-ledger.jsonl",
            registry_path=tmp_path / "registry.json",
            conversions_dir=tmp_path / "conversions",
            findings_store_path=tmp_path / "findings-v2.jsonl",
            mine_fn=steps.mine, convert_fn=steps.convert, gate_fn=_stub_gate,
            now=NOW)
    assert not (tmp_path / "cycle-ledger.jsonl").exists()  # no row consumed


def test_deterministic_scorecard_body_identical_inputs(tmp_path):
    """AC6/NFR-1: same inputs (+ fixed now) → identical scorecard bodies
    (byte-identical artifacts)."""
    cards = []
    for run in range(2):
        sub = tmp_path / f"run{run}"
        sub.mkdir()
        steps = _FakeSteps(sub, [("h1", "CONVERTED", "MINED")])
        ledger = sub / "cycle-ledger.jsonl"
        result = _run_one_cycle(sub, steps, ledger=ledger)
        cards.append(Path(result["scorecard_path"]).read_bytes())
    assert cards[0] == cards[1]


def test_mine_failure_fails_loud_before_any_ledger_row(tmp_path):
    steps = _FakeSteps(tmp_path, [])
    steps.mine = lambda argv: 3
    out_dir = tmp_path / "workspace"
    tft = _synth_tft(tmp_path, ["fam@IS"])
    with pytest.raises(CR.CycleRunnerError, match="B2 mining step failed"):
        CR.run_cycle(
            cycle_id=CYCLE_ID, tft_dir=tft, backlog_dir=tmp_path / "backlog",
            out_dir=out_dir, probe_what="w", probe_why="w",
            cycle_ledger_path=tmp_path / "cycle-ledger.jsonl",
            registry_path=tmp_path / "registry.json",
            conversions_dir=tmp_path / "conversions",
            findings_store_path=tmp_path / "findings-v2.jsonl",
            mine_fn=steps.mine, convert_fn=steps.convert, gate_fn=_stub_gate,
            now=NOW)
    assert not (tmp_path / "cycle-ledger.jsonl").exists()


# ===========================================================================
# m2-guards: fail-closed anchor gate + cycle-3 emission guard
# ===========================================================================
def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_readings(*, base=None, count=8, close_offset_seconds=0,
                    freshness_seconds=120, step_minutes=5):
    """Clean sustained evidence: readings every 5 min, bar closes exactly on
    (or close_offset_seconds off) the 5-min boundary, freshness 120s."""
    base = base or datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
    readings = []
    for i in range(count):
        close = base + timedelta(minutes=step_minutes * i)
        observed = close + timedelta(seconds=freshness_seconds)
        readings.append({
            "observed_at_utc": _iso(observed),
            "bar_close_utc": _iso(close + timedelta(
                seconds=close_offset_seconds)),
            "freshness_seconds": freshness_seconds - close_offset_seconds,
        })
    return readings


def _clean_evidence(**kwargs):
    return {"symbols": {"XAUUSD": {"readings": _clean_readings(**kwargs)}}}


def _write_review(tmp_path: Path) -> Path:
    from rsi_v2 import b0_gate as B0
    review = {"cells": {cid: {"bars": {"window_start": "2024-09-06",
                                       "window_end": "2024-09-10",
                                       "bar_cap": 60000}}
                        for cid in B0.ANCHOR_CELL_IDS}}
    p = tmp_path / "cycle-003-review.json"
    p.write_text(json.dumps(review), encoding="utf-8")
    return p


def _write_anchor_manifest(tmp_path: Path, *, out=None, evidence=None,
                           now=NOW) -> tuple[Path, dict]:
    from rsi_v2 import anchor_set as AS
    from rsi_v2 import artifacts as A
    ev = evidence if evidence is not None else _clean_evidence()
    fre = {"watcher_event_ref": "watcher-505b3122:sustained-recovery",
           "freshness_readings": ev["symbols"]["XAUUSD"]["readings"]}
    payload = AS.build_manifest(boundary_evidence=ev,
                                first_record_evidence=fre,
                                review_path=_write_review(tmp_path), now=now)
    out = out or tmp_path / "v2-anchor-set.json"
    A.write_json_atomic(out, payload)
    return out, payload


def _run_kwargs(tmp_path, **over):
    out_dir = over.get("out_dir", tmp_path / "workspace")
    tft_dir = over.get("tft_dir") or _synth_tft(out_dir, ["fam@IS"])
    kw = dict(
        cycle_id=CYCLE_ID,
        tft_dir=tft_dir,  # co-located (rel refs)
        backlog_dir=tmp_path / "backlog", out_dir=out_dir,
        probe_what="seasonal lens", probe_why="prior undersamples it",
        cycle_ledger_path=tmp_path / "cycle-ledger.jsonl",
        registry_path=tmp_path / "registry.json",
        conversions_dir=out_dir / "conversions",  # co-located (rel refs)
        findings_store_path=tmp_path / "findings-v2.jsonl",
        v1_path=tmp_path / "findings-v1.json",
        anchor_manifest_path=tmp_path / "v2-anchor-set.json",
        mine_fn=None, convert_fn=None, gate_fn=None, now=NOW)
    kw.update(over)
    return kw


def test_missing_manifest_blocks_cycle_open_without_consuming_ordinal(tmp_path):
    steps = _FakeSteps(tmp_path, [])
    kw = _run_kwargs(tmp_path)  # no manifest at anchor_manifest_path
    kw.update(mine_fn=steps.mine, convert_fn=steps.convert)
    with pytest.raises(AS.AnchorGateBlocked):
        CR.run_cycle(**kw)
    rows = CR.read_ledger(kw["cycle_ledger_path"])
    assert [r["kind"] for r in rows] == [CR.KIND_BLOCKED]
    assert rows[0]["reason"].startswith("v2-anchor-set manifest missing")
    assert "fails CLOSED" in rows[0]["reason"]
    assert CR.next_cycle_number(rows) == 1  # no ordinal consumed


def test_schema_mismatched_manifest_blocks_cycle_open(tmp_path):
    """Negative AC (round-2 amendment 3): a schema-mismatched manifest is a
    tested BLOCKED path, not instruction-only."""
    manifest_path = tmp_path / "v2-anchor-set.json"
    manifest_path.write_text(json.dumps({"schema": "some-other-schema"}),
                             encoding="utf-8")
    steps = _FakeSteps(tmp_path, [])
    kw = _run_kwargs(tmp_path, mine_fn=steps.mine, convert_fn=steps.convert)
    with pytest.raises(AS.AnchorGateBlocked, match="foreign schema"):
        CR.run_cycle(**kw)
    rows = CR.read_ledger(kw["cycle_ledger_path"])
    assert [r["kind"] for r in rows] == [CR.KIND_BLOCKED]


def test_hash_replaced_manifest_blocks_next_cycle_open(tmp_path):
    """Round-3 amendment 1: hash-unchanged governs the chain's life — a
    replaced (re-recorded) manifest LOUDLY blocks the next cycle-open with
    the defect-card + re-anchor instruction."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    manifest_path, first = _write_anchor_manifest(tmp_path)
    steps = _FakeSteps(tmp_path, [("h1", "CONVERTED", "MINED")])
    kw = _run_kwargs(tmp_path, cycle_id="2026-03-03",
                     cycle_ledger_path=ledger,
                     mine_fn=steps.mine, convert_fn=steps.convert)
    result = CR.run_cycle(**kw)  # cycle 1 under the real gate
    assert result["cycle_number"] == 1
    assert result["ledger_row"]["anchor"]["manifest_sha256"] == \
        first["manifest_sha256"]

    # re-record a DIFFERENT valid manifest over the same path
    _write_anchor_manifest(tmp_path, out=manifest_path,
                           evidence=_clean_evidence(base=datetime(
                               2026, 3, 3, 11, 0, 0, tzinfo=timezone.utc)),
                           now=datetime(2026, 3, 3, 12, 0, 0,
                                        tzinfo=timezone.utc))
    kw2 = _run_kwargs(tmp_path, cycle_id="2026-03-04",
                      cycle_ledger_path=ledger,
                      mine_fn=steps.mine, convert_fn=steps.convert)
    with pytest.raises(AS.AnchorGateBlocked, match="hash CHANGED"):
        CR.run_cycle(**kw2)
    rows = CR.read_ledger(ledger)
    assert [r["kind"] for r in rows] == [CR.KIND_CYCLE, CR.KIND_BLOCKED]
    assert "defect card" in rows[-1]["reason"]


def test_anchor_field_propagates_and_cycle3_verdict_window(tmp_path):
    """Real-gate cycles: anchor hash + authority ride every cycle row; the
    N=3 decision row flips pending → verdict → concluded exactly at cycle
    3/4 (Rin INFO-3 verdict-window context)."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    _write_anchor_manifest(tmp_path)
    steps = _FakeSteps(tmp_path, [("h1", "CONVERTED", "MINED"),
                                  ("h2", "NOT-CONVERTED", "ADVERSARIAL")])
    decisions = []
    for n, cid in enumerate(("2026-03-03", "2026-03-04", "2026-03-05",
                             "2026-03-06"), start=1):
        kw = _run_kwargs(tmp_path, cycle_id=cid, cycle_ledger_path=ledger,
                         mine_fn=steps.mine, convert_fn=steps.convert)
        result = CR.run_cycle(**kw)
        assert result["cycle_number"] == n
        assert result["ledger_row"]["anchor"]["authority"].startswith(
            "Program-6")
        card = json.loads(Path(result["scorecard_path"]).read_text(
            encoding="utf-8"))
        decisions.append(card["meta_test"]["decision"])
    assert [d["status"] for d in decisions] == [
        "pending", "pending", "verdict", "concluded"]
    # MINED 1/1 vs prior 0/1: Newcombe upper bound > 0 → no flag (strict).
    assert decisions[2]["thesis_not_supported"] is False
    assert decisions[3]["reason"].startswith("verdict window was cycle 3")


def test_emission_guard_pins_cycle3_loud_failure(tmp_path):
    """AC3 negative path: cycle 3 missing its scorecard emission → marker
    row (explicit failure state, cycle_3=True) + raised error naming Rin
    INFO-3 — never a silent skip."""
    ledger = tmp_path / "cycle-ledger.jsonl"
    # cycle 3, artifact missing entirely
    with pytest.raises(CR.CycleRunnerError, match="cycle 3"):
        CR.guard_scorecard_emission(tmp_path / "absent.json", 3, ledger,
                                    now=NOW)
    rows = CR.read_ledger(ledger)
    assert rows[-1]["kind"] == CR.KIND_EMISSION_MISSING
    assert rows[-1]["cycle_3"] is True
    assert rows[-1]["cycle_number"] == 3
    assert "INFO-3" in rows[-1]["reason"]
    # non-cycle-3 missing emission still loud, cycle_3 flag False
    with pytest.raises(CR.CycleRunnerError, match="cycle 4"):
        CR.guard_scorecard_emission(tmp_path / "absent.json", 4, ledger,
                                    now=NOW)
    rows = CR.read_ledger(ledger)
    assert rows[-1]["cycle_3"] is False
    # corrupted artifact (bytes tampered under a valid sidecar) → loud
    good = tmp_path / "scorecard.json"
    card = {"schema": SC.SCORECARD_SCHEMA, "cycle_id": "x"}
    from rsi_v2 import artifacts as A
    A.write_json_atomic(good, card)
    A.write_checksum_sidecar(good)
    good.write_text(json.dumps({"schema": SC.SCORECARD_SCHEMA,
                                "cycle_id": "tampered"}),
                    encoding="utf-8")
    with pytest.raises(CR.CycleRunnerError, match="verifiable scorecard"):
        CR.guard_scorecard_emission(good, 7, ledger, now=NOW)
    # a verified emission appends nothing
    A.write_json_atomic(good, card)
    A.write_checksum_sidecar(good)
    before = len(CR.read_ledger(ledger))
    CR.guard_scorecard_emission(good, 7, ledger, now=NOW)
    assert len(CR.read_ledger(ledger)) == before


# ---------------------------------------------------------------------------
# m3-interior-provenance: feed-quality block behavior
# ---------------------------------------------------------------------------
def test_interior_feed_quality_verified_unverified_degraded(tmp_path):
    tft = _synth_tft(tmp_path, ["fam@IS"])
    ledger = tmp_path / "conv.jsonl"
    from rsi_v2 import conversion_ledger as CL
    CL.append_row(ledger, _ledger_row("h1", "CONVERTED"))
    fq = CR.interior_feed_quality(tft_dir=tft,
                                  conversion_ledger_path=ledger)
    assert fq["status"] == "ok"
    assert {c["status"] for c in fq["checks"]} == {"verified"}
    # sidecar removed → unverified (flagged, never silent)
    (tmp_path / "conv.jsonl.sha256").unlink()
    fq2 = CR.interior_feed_quality(tft_dir=tft, conversion_ledger_path=ledger)
    assert fq2["status"] == "degraded"
    assert any(c["status"] == "unverified" for c in fq2["checks"])
    # bytes tampered under a stale sidecar → degraded
    A.write_checksum_sidecar(ledger)
    ledger.write_text(
        json.dumps(_ledger_row("h1", "TAMPERED")) + "\n", encoding="utf-8")
    fq3 = CR.interior_feed_quality(tft_dir=tft, conversion_ledger_path=ledger)
    assert fq3["status"] == "degraded"
    assert any(c["status"] == "degraded" for c in fq3["checks"])
    # absent input → honest absent-input row (not fabricated)
    fq4 = CR.interior_feed_quality(tft_dir=tft,
                                   conversion_ledger_path=tmp_path / "nope")
    assert any(c["status"] == "absent-input" for c in fq4["checks"])
    # operator observation carried verbatim
    obs = {"source": "watcher-505b3122", "note": "interior clean"}
    fq5 = CR.interior_feed_quality(tft_dir=tft, conversion_ledger_path=ledger,
                                   feed_observation=obs)
    assert fq5["feed_observation"] == obs


def test_degraded_feed_quality_flags_scorecard_and_ledger_row(tmp_path):
    """The TFT is consumed by EVERY cycle: tampering its bytes under a
    stale sidecar makes the NEXT cycle's interior check flag the scorecard
    + ledger row degraded — kill-line inputs are never unflagged."""
    _write_anchor_manifest(tmp_path)
    steps = _FakeSteps(tmp_path, [("h1", "CONVERTED", "MINED")])
    kw = _run_kwargs(tmp_path, cycle_id="2026-03-03",
                     mine_fn=steps.mine, convert_fn=steps.convert)
    result = CR.run_cycle(**kw)
    assert result["ledger_row"]["feed_quality"]["status"] == "ok"
    # tamper the TFT header AFTER its sidecar was written (create the tft
    # ONCE — _run_kwargs re-creates it, so reuse the same dir for cycle 2)
    tft_dir = kw["tft_dir"]
    tft_header = Path(tft_dir) / C.TFT_HEADER_NAME
    header = json.loads(tft_header.read_text(encoding="utf-8"))
    header["provenance_notes"] = {"tampered": True}
    tft_header.write_text(json.dumps(header), encoding="utf-8")
    kw2 = _run_kwargs(tmp_path, cycle_id="2026-03-04",
                      tft_dir=tft_dir,
                      mine_fn=steps.mine, convert_fn=steps.convert)
    result2 = CR.run_cycle(**kw2)
    fq = result2["ledger_row"]["feed_quality"]
    assert fq["status"] == "degraded"
    assert any(c["status"] == "degraded" for c in fq["checks"])
    card2 = json.loads(Path(result2["scorecard_path"]).read_text(
        encoding="utf-8"))
    assert card2["feed_quality"]["status"] == "degraded"
    assert card2["scorecard_id"] == SC.scorecard_id(card2)


# ---------------------------------------------------------------------------
# ambiguity band rides the runner's card (card 93b3ef3a, rework r1)
# ---------------------------------------------------------------------------
def _validated_tft_row(cell: str = "fam@IS") -> dict:
    """One contract-valid tft_trade_v1 row with an sl_first booking."""
    from rsi_v2 import features as F
    return {
        "schema": C.TFT_SCHEMA,
        "trade_id": f"{cell}/t000000", "cell_id": cell, "family": "fam",
        "label": "baseline", "symbol": "TEST", "timeframe": "M15",
        "window": "IS", "entry_ts": "2025-01-02T09:00:00Z",
        "exit_ts": "2025-01-02T10:00:00Z", "entry_bar_idx": 0,
        "exit_bar_idx": 4, "bars_held": 4, "side": 1,
        "session_at_entry": "london",
        "entry_price": 100.0, "sl_price": 99.0, "tp_price": 102.0,
        "exit_reason": "sl_first", "outcome_r": -1.0,
        "outcome_r_gross": -1.0, "cost_modeled": False,
        "mfe_r": 0.5, "mae_r": -1.0,
        "features": {k: None for k in F.FEATURE_KEYS},
        "provenance": {k: "blocked" for k in F.PROVENANCE_KEYS},
    }


def test_compose_scorecard_carries_ambiguity_band(tmp_path):
    """The runner's card OVERWRITES the convert hook's provisional one, so
    compose_scorecard must pass the tft rows into build_scorecard: the
    returned card's cells.cells_expectancy carries the band beside the
    expectancy (floor/point/ceiling) for the cell."""
    tft = _synth_tft(tmp_path, ["fam@IS"])
    row = _validated_tft_row()
    (tft / C.TFT_ROWS_NAME).write_text(json.dumps(row) + "\n",
                                       encoding="utf-8")
    card = CR.compose_scorecard(
        cycle_id=CYCLE_ID, run_id=f"{CYCLE_ID}-n001", code_commit="c0ffee00",
        ledger_path=tmp_path / "absent-ledger.jsonl",
        findings_store_path=tmp_path / "absent-findings.jsonl",
        v1_path=tmp_path / "absent-v1.json", tft_dir=tft,
        cells_report={"cells_tested": 1, "qualifiers": 1},
        run_summary={}, meta_test_records=None, cycle_number=1, now=NOW)
    sub = card["cells"]["cells_expectancy"]
    assert sub["status"] == "ok"
    band_row = sub["rows"][0]
    assert band_row["cell_id"] == "fam@IS"
    for key in ("expectancy_floor_r", "expectancy_point_r",
                "expectancy_ceiling_r"):
        assert key in band_row
    assert band_row["n_sl_first"] == 1
    # stop-first booked -1; target-first re-books (102-100)/1 = +2
    assert band_row["expectancy_floor_r"] == -1.0
    assert band_row["expectancy_point_r"] == -1.0
    assert band_row["expectancy_ceiling_r"] == 2.0
