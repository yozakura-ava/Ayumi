"""Wave-1 hypothesis generators."""

from forex_bot.hopper.generators.g2_regime_gap import RegimeGapFinder
from forex_bot.hopper.generators.g5_forward_test_anomaly import ForwardTestAnomalyDetector

__all__ = ["ForwardTestAnomalyDetector", "RegimeGapFinder"]
