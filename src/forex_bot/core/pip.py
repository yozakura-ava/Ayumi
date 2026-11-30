class PipCalculator:
    """Pip size and spread calculations.

    .. deprecated:: 2026-11-30
        The price-magnitude heuristic in :meth:`pip_value` mis-classifies
        XAUUSD (~2000 -> 0.01 instead of the cTrader gold pip 0.1) and
        crypto majors. It is retained ONLY as a fallback for callers that
        have no symbol context. Symbol-aware callers MUST use
        :meth:`pip_size` (backed by ``utils.pip_value.pip_value_for_symbol``
        — the single source of truth); see card 06cfc9e4.
    """

    _warned_no_symbol = False

    @staticmethod
    def pip_value(price: float) -> float:
        if price >= 50.0:
            return 0.01
        elif price >= 1.0:
            return 0.0001
        else:
            return 0.00000001

    @staticmethod
    def pip_size(price: float, symbol: str | None = None) -> float:
        """Pip size in price units for ``symbol`` when known, else legacy price heuristic.

        Symbol-aware path delegates to ``utils.pip_value.pip_value_for_symbol``
        (canonical). The no-symbol fallback logs a warning because its result
        is SUSPECT for metals/crypto (card 06cfc9e4).
        """
        if symbol:
            try:
                from utils.pip_value import pip_value_for_symbol

                return pip_value_for_symbol(symbol)
            except ValueError:
                pass  # unrecognised symbol name -> legacy heuristic below
        if not PipCalculator._warned_no_symbol:
            import logging

            logging.getLogger(__name__).warning(
                "pip_size() called without a symbol (price=%.5g) — using the "
                "legacy price heuristic whose result is SUSPECT for "
                "XAUUSD/crypto (card 06cfc9e4)",
                price,
            )
            PipCalculator._warned_no_symbol = True
        return PipCalculator.pip_value(price)
        if price >= 50.0:
            return 0.01
        elif price >= 1.0:
            return 0.0001
        else:
            return 0.00000001

    @staticmethod
    def pips_to_price(price: float, pips: float) -> float:
        return pips * PipCalculator.pip_value(price)

    @staticmethod
    def price_to_pips(price: float, price_diff: float) -> float:
        pv = PipCalculator.pip_value(price)
        return price_diff / pv if pv > 0 else 0.0
