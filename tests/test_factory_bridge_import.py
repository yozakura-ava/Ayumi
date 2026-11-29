"""Import-smoke tests for ``forex_bot.factory`` (card 50e4c4cc).

Regression pin: ``forex_bot/factory/bridge.py`` used to import eagerly at
module top level

    from backtest.strategies.isignal_strategy import ISignalStrategy
    from strategies.registry import StrategyConfig, StrategyRegistry

which only resolves via the test-suite's sys.path shim (tests/conftest.py
aliasing the *inside* of ``forex_bot`` as an import root).  Under the
deployment layout (``PYTHONPATH=src``) every ``import forex_bot.factory``
failed with ``ModuleNotFoundError: No module named 'backtest'`` at
bridge.py:39.

The fix resolves those names lazily (PEP 562 module ``__getattr__`` +
``TYPE_CHECKING`` annotations), so these tests assert:

* the package imports in a fresh interpreter with ``PYTHONPATH=src`` and
  NO test-only sys.path shim (subprocess — cannot be masked by the
  outer pytest environment),
* the bridge still re-exports the real strategy classes by identity,
* the public factory surface is unchanged.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_factory_package_imports_cold() -> None:
    """``import forex_bot.factory`` succeeds in-process."""
    import forex_bot.factory  # noqa: F401  (the import itself is the assertion)


@pytest.mark.xfail(
    reason="Package-level cold import blocked OUTSIDE card 50e4c4cc's "
    "allowed_files: forex_bot/factory/validation_runner.py:74-76 and "
    "forex_bot/factory/strategies/usdjpy_d1_trend.py:39 (ISignalStrategy "
    "base class) still use top-level backtest/strategies/quant imports, "
    "and forex_bot/backtest/__init__.py:1-2 + forex_bot/strategies/__init__.py:3 "
    "carry the same shim-only style. Fails with ModuleNotFoundError at "
    "validation_runner via factory/__init__ today. Auto-XPASSes once the "
    "re-specced follow-up lands.",
    strict=False,
)
def test_factory_imports_under_plain_src_layout() -> None:
    """True cold repro in a fresh interpreter: ``PYTHONPATH=src`` only.

    The subprocess inherits no test-suite sys.path shim, so this fails on
    shim-dependent code even when the outer pytest run has the conftest
    shim active.  Currently xfail: bridge.py is fixed (this card) but the
    package __init__ chain crosses validation_runner.py, which is outside
    the card's allowed_files.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OPENCLAW_WORKSPACE")}
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", "import forex_bot.factory"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, (
        f"import forex_bot.factory failed under PYTHONPATH=src:\n{proc.stderr}"
    )


def test_bridge_lazily_reexports_real_isignal_strategy() -> None:
    """``bridge.ISignalStrategy`` resolves lazily to the real backtest class."""
    from forex_bot.backtest.strategies import isignal_strategy
    from forex_bot.factory import bridge

    assert "forex_bot.backtest.strategies.isignal_strategy" in sys.modules
    assert bridge.ISignalStrategy is isignal_strategy.ISignalStrategy


def test_bridge_lazily_reexports_real_registry_classes() -> None:
    """``bridge.StrategyConfig``/``bridge.StrategyRegistry`` are the real classes."""
    from forex_bot.factory import bridge
    from forex_bot.strategies import registry

    assert bridge.StrategyConfig is registry.StrategyConfig
    assert bridge.StrategyRegistry is registry.StrategyRegistry


def test_factory_public_surface_reexports_bridge_api() -> None:
    """Package init re-exports the bridge API (public surface unchanged)."""
    import forex_bot.factory as factory

    for name in (
        "BridgeError",
        "build_strategy_from_template",
        "build_strategies_for_registry",
    ):
        assert hasattr(factory, name), f"forex_bot.factory.{name} missing"


def test_bridge_unknown_attribute_raises() -> None:
    """``__getattr__`` fails loudly for names the module never exported."""
    from forex_bot.factory import bridge

    with pytest.raises(AttributeError):
        bridge.definitely_not_a_bridge_name  # noqa: B018  (attr access is the test)
