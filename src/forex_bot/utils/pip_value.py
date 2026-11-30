"""Symbol-aware pip-size lookup for cTrader instruments.

The previous price-based heuristic (price >= 50 → JPY pip) mis-classified
XAUUSD because gold's ~1900-2200 price range triggered the JPY branch.
That corrupted all XAUUSD backtest results. This module replaces that
heuristic with explicit symbol-name matching.

Pip sizes (cTrader conventions):

* **Forex non-JPY** (EURUSD, GBPUSD, AUDUSD, …): ``0.0001``
* **Forex JPY** (USDJPY, EURJPY, GBPJPY, …): ``0.01``
* **XAUUSD / GOLD**: ``0.1`` (standard cTrader gold pip)
* **XAGUSD / SILVER**: ``0.001``
* **Crypto majors** (BTCUSD, ETHUSD, …): ``1.0`` (whole-dollar pip)

Symbol matching is case-insensitive and tolerant of common aliases
(GOLD↔XAUUSD, SILVER↔XAGUSD).
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Pip size for non-JPY forex pairs (5-digit brokers).
DEFAULT_PIP: float = 0.0001

#: Pip size for JPY-quoted forex pairs (3-digit brokers).
JPY_PIP: float = 0.01

#: Pip size for spot gold on cTrader.
XAU_PIP: float = 0.1

#: Pip size for spot silver on cTrader.
XAG_PIP: float = 0.001

#: Pip size for crypto majors (whole-dollar moves).
CRYPTO_PIP: float = 1.0

#: Symbols whose pip size is NOT the forex default.
_NON_DEFAULT_SYMBOLS: frozenset[str] = frozenset(
    {
        # Precious metals — explicit aliases so "GOLD" and "XAUUSD" both work.
        "XAUUSD",
        "GOLD",
        "XAU",
        "XAGUSD",
        "SILVER",
        "XAG",
        # Major crypto pairs (whole-dollar pip).
        "BTCUSD",
        "ETHUSD",
        "BTCUSDT",
        "ETHUSDT",
    }
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def pip_value_for_symbol(symbol: str) -> float:
    """Return the pip size for ``symbol``.

    Parameters
    ----------
    symbol : str
        Instrument name (case-insensitive). Accepts common aliases
        like ``"GOLD"`` or ``"XAUUSD"``.

    Returns
    -------
    float
        Pip size in price units (e.g. ``0.0001`` for EURUSD, ``0.1`` for XAUUSD).

    Raises
    ------
    ValueError
        If ``symbol`` is empty or not a string.

    Examples
    --------
    >>> pip_value_for_symbol("EURUSD")
    0.0001
    >>> pip_value_for_symbol("USDJPY")
    0.01
    >>> pip_value_for_symbol("XAUUSD")
    0.1
    >>> pip_value_for_symbol("xauusd")  # case-insensitive
    0.1
    """
    if not isinstance(symbol, str):
        raise ValueError(f"symbol must be a string, got {type(symbol).__name__}")
    sym = symbol.strip().upper()
    if not sym:
        raise ValueError("symbol must be a non-empty string")

    # Precious metals (check before JPY to avoid XAUUSD ever hitting JPY branch).
    if sym in {"XAUUSD", "GOLD", "XAU"}:
        return XAU_PIP
    if sym in {"XAGUSD", "SILVER", "XAG"}:
        return XAG_PIP

    # Crypto majors — whole-dollar pip. Match BTC/ETH/USDT prefix heuristics
    # plus the explicit allow-list for safety.
    if sym in _NON_DEFAULT_SYMBOLS or (sym.startswith(("BTC", "ETH")) and sym.endswith(("USD", "USDT"))):
        return CRYPTO_PIP

    # JPY pairs.
    if "JPY" in sym:
        return JPY_PIP

    # Default: standard forex non-JPY pip.
    return DEFAULT_PIP


__all__ = [
    "DEFAULT_PIP",
    "JPY_PIP",
    "XAU_PIP",
    "XAG_PIP",
    "CRYPTO_PIP",
    "pip_value_for_symbol",
]


# ---------------------------------------------------------------------------
# Card e08cbbda — venue-first pip-value-per-lot resolution
# ---------------------------------------------------------------------------
# Craig ruling 2026-11-25T13:45Z: VENUE FIRST. The cTrader number settles
# real P&L; our computed value is fallback ONLY when the venue value is
# missing/invalid. Divergences must be visible (log line) so mis-sized
# venues are caught instead of silently absorbed.

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Relative tolerance (% as fraction) beyond which a venue vs computed-static
#: divergence is logged.
PIPV_DIVERGENCE_TOLERANCE: float = 0.02  # 2%

#: Last-resort pip value per lot (standard FX) when nothing else resolves.
DEFAULT_PIP_VALUE_PER_LOT: float = 10.0

_SOURCE_VENUE = "venue"
_SOURCE_VENUE_DERIVED = "venue_derived"
_SOURCE_COMPUTED_STATIC = "computed_static"
_SOURCE_DEFAULT = "default"


#: ISO currency codes that may appear in a 6-char FX pair symbol.
#: ``XAUUSD``/``XAGUSD`` are 6-char symbols containing USD but are NOT
#: FX pairs — their contract lot size is specific (100 oz), so the FX
#: 100k-lot default must never apply (card f460505e Rin F1).
_FX_CURRENCIES = frozenset(
    {
        "USD", "EUR", "JPY", "GBP", "CHF", "AUD", "NZD", "CAD",
        "SEK", "NOK", "DKK", "PLN", "HUF", "CZK", "MXN", "ZAR",
        "SGD", "HKD", "CNY", "THB", "TRY", "KRW", "INR", "ILS",
    }
)


def _is_fx_pair(symbol: str) -> bool:
    """True for a 6-char FX pair whose non-USD leg is a real currency."""
    if len(symbol) != 6 or "USD" not in symbol:
        return False
    base, quote = symbol[:3], symbol[3:]
    return base in _FX_CURRENCIES and quote in _FX_CURRENCIES


@dataclass(frozen=True)
class PipValueResolution:
    """Result of venue-first pip-value-per-lot resolution.

    Attributes
    ----------
    pip_value_per_lot : float
        The resolved USD value of one pip for one standard lot.
    source : str
        ``"venue"`` (venue numeric accepted), ``"venue_derived"`` (computed
        from venue sizing facts: pip size + lot size + prevailing rate),
        ``"computed_static"`` (our static metadata fallback), or
        ``"default"`` (nothing else available).
    computed_static : float | None
        The static metadata value we compared against, when provided.
    diverged : bool
        True when the venue value and the computed-static value disagree
        beyond ``tolerance``.
    fallback_fired : bool
        True when the venue number was missing/invalid and a lower-priority
        source was used (visibility signal per the card's AC).
    """

    pip_value_per_lot: float
    source: str
    computed_static: float | None = None
    diverged: bool = False
    fallback_fired: bool = False


def _valid_pip_value(value) -> bool:
    """True when ``value`` is a usable positive finite numeric pip value."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    v = float(value)
    return math.isfinite(v) and v > 0.0


def compute_pip_value_per_lot(
    symbol: str,
    price: float | None,
    lot_size: float | None = None,
    pip_size: float | None = None,
) -> float | None:
    """Compute the USD pip value per standard lot from sizing facts + rate.

    - 6-char FX (EURUSD, USDJPY-style): ``pip_size * lot_size`` (USD quote)
      or ``pip_size * lot_size / price`` (USD base, quote converts back to
      USD at the prevailing rate — same convention as tournament/harness
      ``usdjpy_pip_value_per_lot``). A ``None`` lot_size defaults to the
      FX standard 100_000 — safe for FX only.
    - Non-FX venue symbols (XAUUSD, crypto perps): lot size is contract
      specific (XAUUSD = 100 oz/lot), so a ``None`` lot_size returns None
      (card f460505e Rin F1: never fabricate the FX 100k lot for metals —
      the old default produced a 100x pip value on the fallback path).
    - Returns ``None`` when inputs are missing/invalid (caller decides
      fallback).
    """
    if not _valid_pip_value(price):
        return None
    sym = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not sym:
        return None
    is_fx = _is_fx_pair(sym)
    if lot_size is None:
        if not is_fx:
            return None  # contract-specific lot: refusing beats fabricating
        lot = 100_000.0
    else:
        if not isinstance(lot_size, (int, float)) or isinstance(lot_size, bool):
            return None
        lot = float(lot_size)
        if not math.isfinite(lot) or lot <= 0.0:
            return None
    pip = pip_size if pip_size is not None else pip_value_for_symbol(symbol)
    if not _valid_pip_value(pip):
        return None
    if is_fx and sym.startswith("USD"):
        return pip * lot / float(price)
    if is_fx or sym.endswith("USD"):
        return pip * lot
    return None


def resolve_pip_value_per_lot(
    symbol: str,
    venue_value: float | None = None,
    venue_pip_size: float | None = None,
    venue_lot_size: float | None = None,
    price: float | None = None,
    computed_static: float | None = None,
    tolerance: float = PIPV_DIVERGENCE_TOLERANCE,
) -> PipValueResolution:
    """Venue-first pip-value-per-lot resolution (card e08cbbda).

    Priority:
    1. ``venue_value`` — an explicit venue numeric (accepted as-is).
    2. Venue-derived — venue pip size + venue lot size + prevailing rate.
    3. ``computed_static`` — our static metadata (e.g. USDJPY 6.5).
    4. ``DEFAULT_PIP_VALUE_PER_LOT`` (10.0).

    Emits a WARNING log when the fallback fires and when a venue vs
    computed-static divergence exceeds ``tolerance``.
    """
    sym_label = symbol if isinstance(symbol, str) and symbol.strip() else "?"

    # 1. Explicit venue numeric — authoritative.
    if _valid_pip_value(venue_value):
        value = float(venue_value)
        computed = computed_static if _valid_pip_value(computed_static) else None
        diverged = False
        if computed is not None and computed > 0:
            rel = abs(value - computed) / computed
            if rel > tolerance:
                diverged = True
                logger.warning(
                    "PIP_VALUE_DIVERGENCE %s: venue=%.6f vs computed_static=%.6f "
                    "(rel=%.2f%% > %.2f%%) — venue wins (settles real P&L)",
                    sym_label, value, computed, rel * 100.0, tolerance * 100.0,
                )
        return PipValueResolution(
            pip_value_per_lot=value,
            source=_SOURCE_VENUE,
            computed_static=computed,
            diverged=diverged,
            fallback_fired=False,
        )

    # 2. Venue sizing facts + prevailing rate.
    derived = compute_pip_value_per_lot(
        symbol,
        price,
        # Card f460505e Rin F1: pass None (not a fabricated FX lot) so
        # non-FX symbols refuse venue-derived instead of mis-deriving 100x.
        lot_size=venue_lot_size,
        pip_size=venue_pip_size,
    )
    if derived is not None:
        logger.warning(
            "PIP_VALUE_FALLBACK %s: venue numeric missing/invalid — using "
            "venue-derived pip value %.6f/lot (rate=%.5f)",
            sym_label, derived, float(price),
        )
        return PipValueResolution(
            pip_value_per_lot=derived,
            source=_SOURCE_VENUE_DERIVED,
            computed_static=computed_static if _valid_pip_value(computed_static) else None,
            diverged=False,
            fallback_fired=True,
        )

    # 3. Static metadata fallback.
    if _valid_pip_value(computed_static):
        logger.warning(
            "PIP_VALUE_FALLBACK %s: venue value unavailable — using computed "
            "static pip value %.6f/lot",
            sym_label, float(computed_static),
        )
        return PipValueResolution(
            pip_value_per_lot=float(computed_static),
            source=_SOURCE_COMPUTED_STATIC,
            computed_static=float(computed_static),
            diverged=False,
            fallback_fired=True,
        )

    # 4. Last-resort default.
    logger.warning(
        "PIP_VALUE_FALLBACK %s: no venue or computed value available — "
        "using default %.1f/lot",
        sym_label, DEFAULT_PIP_VALUE_PER_LOT,
    )
    return PipValueResolution(
        pip_value_per_lot=DEFAULT_PIP_VALUE_PER_LOT,
        source=_SOURCE_DEFAULT,
        computed_static=None,
        diverged=False,
        fallback_fired=True,
    )


__all__ = list(__all__) + [
    "DEFAULT_PIP_VALUE_PER_LOT",
    "PIPV_DIVERGENCE_TOLERANCE",
    "PipValueResolution",
    "compute_pip_value_per_lot",
    "resolve_pip_value_per_lot",
]
