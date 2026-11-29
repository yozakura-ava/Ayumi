"""tft_trade_v1 read contract — the B1 consumer-compatibility exit gate (AC5).

ONE contract module, TWO consumers (RSI2-4): the mining job (B2) and the
filter lab (B3) both read the Trade Feature Table THROUGH this module, so a
schema/semantics change is a contract event that breaks both loudly here —
never a silent drift discovered mid-mining.

The contract pins:
  * schema string  ("tft_trade_v1" in the header AND every row)
  * the trade identity + outcome fields every consumer may rely on
  * the feature field set and the 11 provenance groups (imported from
    ``rsi_v2.features`` so the producer and the contract cannot drift apart)
  * the provenance grammar (RSI2-16): primary | fallback:<citation> | blocked
  * blocked features carry NO value (None) — carry-blocked never proxies
  * per-cohort feature admissibility: the header's coverage report is the
    ONLY source for what is mineable per cohort (<80% coverage -> excluded,
    reported); consumers that skip this check are NOT conforming consumers
    (the mining fixture demonstrates the required consultation).

Artifact layout (written by ``rsi_v2.tft``):
    <tft_dir>/tft_header.json   # schema, feature keys, provenance notes,
                                # per-cohort coverage + excluded features,
                                # cell manifest + integrity checksums
    <tft_dir>/tft_trade_v1.jsonl  # one JSON row per trade (schema-tagged)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

TFT_SCHEMA = "tft_trade_v1"
TFT_HEADER_NAME = "tft_header.json"
TFT_ROWS_NAME = "tft_trade_v1.jsonl"
HEADER_SCHEMA = "ayumi-tft-header-v1"

#: Trade identity + outcome fields every consumer may rely on (RSI2-1 set).
REQUIRED_TRADE_FIELDS = (
    "trade_id", "cell_id", "family", "label", "symbol", "timeframe", "window",
    "entry_ts", "exit_ts", "entry_bar_idx", "exit_bar_idx", "bars_held",
    "side", "exit_reason", "outcome_r", "outcome_r_gross", "mfe_r", "mae_r",
    "cost_modeled",
)

#: Per-cohort coverage floor (RSI2-16): below this a feature is EXCLUDED.
COVERAGE_FLOOR = 0.80


class TftContractError(RuntimeError):
    """Loud contract violation (schema drift, missing fields, bad grammar)."""


def _validate_provenance(flag: str, key: str) -> None:
    if flag == "primary":
        return
    if flag == "blocked" or flag.startswith("blocked:"):
        return
    if flag.startswith("fallback:") and len(flag) > len("fallback:"):
        return
    raise TftContractError(
        f"row provenance[{key}] = {flag!r} violates the RSI2-16 grammar "
        "(primary | fallback:<citation> | blocked)")


def validate_row(row: dict[str, Any], strict_features: bool = True) -> None:
    """Validate ONE tft_trade_v1 row against the contract (loud)."""
    if row.get("schema") != TFT_SCHEMA:
        raise TftContractError(
            f"row {row.get('trade_id')!r}: schema {row.get('schema')!r} != {TFT_SCHEMA!r}")
    missing = [f for f in REQUIRED_TRADE_FIELDS if f not in row]
    if missing:
        raise TftContractError(f"row {row.get('trade_id')!r}: missing fields {missing}")
    features = row.get("features")
    provenance = row.get("provenance")
    if strict_features:
        from rsi_v2.features import FEATURE_KEYS, PROVENANCE_KEYS
        if not isinstance(features, dict) or not isinstance(provenance, dict):
            raise TftContractError(
                f"row {row.get('trade_id')!r}: features/provenance sections missing "
                "(empty sections are refused — never approximate)")
        f_missing = [k for k in FEATURE_KEYS if k not in features]
        if f_missing:
            raise TftContractError(f"row {row.get('trade_id')!r}: features missing {f_missing}")
        p_missing = [k for k in PROVENANCE_KEYS if k not in provenance]
        if p_missing:
            raise TftContractError(
                f"row {row.get('trade_id')!r}: provenance missing {p_missing}")
        for key, flag in provenance.items():
            _validate_provenance(flag, key)
            value = features.get(_value_key(key), None)
            if flag == "blocked" or flag.startswith("blocked:"):
                if value is not None:
                    raise TftContractError(
                        f"row {row.get('trade_id')!r}: blocked feature {key} carries "
                        f"value {value!r} — carry-blocked features never proxy silently")
            elif value is None:
                raise TftContractError(
                    f"row {row.get('trade_id')!r}: {flag!r} provenance on {key} "
                    "with a None value")


#: provenance group -> the row's primary value field for the None-check.
_VALUE_KEY_FOR_GROUP = {
    "session": "session",
    "day_of_week": "day_of_week",
    "entry_hour": "entry_hour_utc",
    "atr_tercile": "atr14",
    "atr_vs_sma20": "atr_vs_sma20",
    "spread_percentile": "spread_percentile",
    "htf_alignment": "htf_state",
    "vwap255": "vwap255_side",
    "rsi_state": "rsi14",
    "adx": "adx14",
    "streak": "streak_length",
}


def _value_key(group: str) -> str:
    return _VALUE_KEY_FOR_GROUP.get(group, group)


def open_tft(tft_dir: Path) -> dict[str, Any]:
    """Open a tft_trade_v1 table, validating the header (loud).

    Returns the header. Row-level validation happens per row on iteration;
    the header's coverage report is exposed via ``cohort_coverage`` /
    ``excluded_features``.
    """
    tft_dir = Path(tft_dir)
    header_path = tft_dir / TFT_HEADER_NAME
    if not header_path.exists():
        raise TftContractError(f"tft header missing: {header_path}")
    header = json.loads(header_path.read_text(encoding="utf-8"))
    if header.get("schema") != HEADER_SCHEMA:
        raise TftContractError(
            f"tft header schema {header.get('schema')!r} != {HEADER_SCHEMA!r}")
    if header.get("tft_schema") != TFT_SCHEMA:
        raise TftContractError(
            f"tft table version {header.get('tft_schema')!r} != {TFT_SCHEMA!r} — "
            "contract change: consumers must not read a foreign table version")
    if not (tft_dir / TFT_ROWS_NAME).exists():
        raise TftContractError(f"tft rows missing: {tft_dir / TFT_ROWS_NAME}")
    if not isinstance(header.get("coverage"), dict) or not header["coverage"]:
        raise TftContractError("tft header lacks a coverage report (RSI2-16 requires it)")
    if "provenance_notes" not in header:
        raise TftContractError("tft header lacks provenance_notes")
    return header


def iter_rows(tft_dir: Path, validate: bool = True) -> Iterator[dict[str, Any]]:
    """Iterate tft_trade_v1 rows, validating each against the contract."""
    rows_path = Path(tft_dir) / TFT_ROWS_NAME
    with rows_path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TftContractError(f"tft row {lineno}: invalid JSON: {exc}") from exc
            if validate:
                validate_row(row)
            yield row


def cohort_coverage(header: dict[str, Any], cohort: str) -> dict[str, float]:
    """Coverage per feature group for ONE cohort (cell), from the header."""
    cov = header["coverage"].get(cohort)
    if cov is None:
        raise TftContractError(f"cohort {cohort!r} absent from the tft coverage report")
    return cov


def excluded_features(header: dict[str, Any], cohort: str) -> list[str]:
    """Feature groups EXCLUDED from mining for this cohort (< 80% coverage)."""
    excluded = header.get("excluded_features", {}).get(cohort)
    if excluded is None:
        raise TftContractError(
            f"cohort {cohort!r} absent from the tft exclusion report")
    return list(excluded)
