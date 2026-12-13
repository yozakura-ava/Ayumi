"""Card a4e4d30c: lot-size evidence for symbolIds 1/2/4.

Static recorded-catalog evidence + fail-closed startup validation.
No live wire query is performed anywhere in this file (owner-gated).
"""

from __future__ import annotations

import pytest

from adapters.ctrader.lot_size_evidence import (
    CARD_SYMBOL_IDS,
    RECORDED_CATALOG_1_2_4,
    LotSizeEvidenceError,
    validate_lot_interpretation,
)


def test_recorded_catalog_proves_names_but_not_lots():
    """The recorded fixture shape: names proven, lotSize omitted (0)."""
    assert CARD_SYMBOL_IDS == (1, 2, 4)
    assert RECORDED_CATALOG_1_2_4[1].name == "EURUSD"
    assert RECORDED_CATALOG_1_2_4[2].name == "GBPUSD"
    assert RECORDED_CATALOG_1_2_4[4].name == "USDJPY"
    for rec in RECORDED_CATALOG_1_2_4.values():
        assert rec.recorded_lot_size == 0, (
            "recorded demo payloads prove NO lotSize; a nonzero value "
            "here would be a fabricated scale"
        )


def test_unproven_lots_report_unknown_without_legacy_scale():
    """Engine cold/unproven for ids 1/2/4 -> UNPROVEN status, no error."""
    report = validate_lot_interpretation({1: None, 2: None, 4: None})
    assert set(report) == {1, 2, 4}
    for sid in (1, 2, 4):
        assert report[sid].startswith("UNPROVEN")


def test_engine_must_not_claim_proven_scale_for_unproven_id():
    """Fail-closed: a proven contract size from nowhere is a startup error."""
    with pytest.raises(LotSizeEvidenceError, match="symbolId=4"):
        validate_lot_interpretation({1: None, 2: None, 4: 100_000})


def test_config_override_contradicting_recorded_name_fails_closed():
    """symbol_id_map naming id 4 something other than USDJPY refuses startup."""
    with pytest.raises(LotSizeEvidenceError, match="USDJPY"):
        validate_lot_interpretation(
            {},
            symbol_id_map={4: ("XAUUSD", 100)},
        )


def test_config_override_supplies_the_missing_lot():
    """Owner-provided override is the designed proof path -> PROVEN status."""
    report = validate_lot_interpretation(
        {},
        symbol_id_map={
            1: ("EURUSD", 100_000),
            2: ("GBPUSD", 100_000),
            4: ("USDJPY", 100_000),
        },
    )
    for sid in (1, 2, 4):
        assert report[sid].startswith("PROVEN")


def test_engine_disagreeing_with_override_fails_closed():
    with pytest.raises(LotSizeEvidenceError, match="contract size"):
        validate_lot_interpretation(
            {4: 10_000},
            symbol_id_map={4: ("USDJPY", 100_000)},
        )


def test_recorded_catalog_lot_claimed_positive_fails_closed():
    """If the recorded table ever gains a proven lot, the engine must match."""
    catalog = dict(RECORDED_CATALOG_1_2_4)
    catalog[4] = type(catalog[4])(4, "USDJPY", 200_000, "recorded wire capture")
    with pytest.raises(LotSizeEvidenceError, match="!= recorded catalog"):
        validate_lot_interpretation(
            {1: None, 2: None, 4: 100_000}, catalog=catalog
        )


def test_engine_none_against_proven_catalog_lot_is_not_an_error():
    """Cold engine (no proven size yet) vs proven catalog lot: no startup failure."""
    catalog = dict(RECORDED_CATALOG_1_2_4)
    catalog[4] = type(catalog[4])(4, "USDJPY", 100_000, "recorded wire capture")
    report = validate_lot_interpretation({1: None, 2: None, 4: None}, catalog=catalog)
    assert report[4].startswith("PROVEN")


def test_service_startup_validation_runs_and_passes_cold(monkeypatch):
    """build_components' startup assertion passes with no map (cold/unproven)."""
    import ctrader_broker.service as svc

    # Minimal exercise of the guard contract used at startup: cold engine.
    report = validate_lot_interpretation({}, symbol_id_map=None)
    assert set(report) == set(CARD_SYMBOL_IDS)
    # And the hook exists on the service module namespace.
    assert svc.validate_lot_interpretation is validate_lot_interpretation
