"""Ayumi cTrader connection broker (CB1) — sole session owner.

Public surface:
    BrokerClient      — the ONLY sanctioned consumer path (client.py)
    BrokerConfig      — path anchoring to the canonical credential root
    Broker*Error      — loud-failure hierarchy (errors.py)

Fail-closed by design: broker socket absent = loud hard error everywhere;
no direct-connection fallback exists in this package (see runbook:
docs/runbooks/ctrader-broker-runbook.md).
"""

from ctrader_broker.config import BrokerConfig, default_socket_path
from ctrader_broker.errors import (
    BrokerError,
    BrokerBadRequestError,
    BrokerNotConnectedError,
    BrokerOwnershipError,
    BrokerProtocolError,
    BrokerUnavailableError,
)
from ctrader_broker.client import (
    BrokerClient,
    BrokerFeedClient,
    broker_status_or_die,
)

__version__ = "2.0.0-cb2"

__all__ = [
    "BrokerClient",
    "BrokerFeedClient",
    "BrokerConfig",
    "BrokerError",
    "BrokerBadRequestError",
    "BrokerNotConnectedError",
    "BrokerOwnershipError",
    "BrokerProtocolError",
    "BrokerUnavailableError",
    "broker_status_or_die",
    "default_socket_path",
    "__version__",
]
