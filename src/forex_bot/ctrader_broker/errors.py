"""Broker exception hierarchy — shared by broker service and client.

CB1 fail-closed rule: every failure a consumer can see is an EXCEPTION or a
nonzero process exit — never a silent fallback. There is no code path in this
package that substitutes a direct cTrader connection when the broker is
absent; the client raises :class:`BrokerUnavailableError` instead.
"""

from __future__ import annotations


class BrokerError(Exception):
    """Base class for all ctrader_broker errors."""

    #: Machine-readable wire error code (protocol.py ``E_*`` constants).
    code = "E_BROKER"


class BrokerUnavailableError(BrokerError):
    """The broker socket is absent, refused, or timed out — broker is DOWN.

    Raised loudly on the consumer side. This is the designed failure for
    AC-3: consumers must exit nonzero, never degrade silently.
    """

    code = "E_UNAVAILABLE"


class BrokerProtocolError(BrokerError):
    """The broker answered with an error envelope (or an unparseable reply)."""

    code = "E_PROTOCOL"

    def __init__(self, message: str, *, error_code: str = "E_PROTOCOL") -> None:
        super().__init__(message)
        self.error_code = error_code


class BrokerBadRequestError(BrokerError):
    """Broker-side: the REQUEST ITSELF is malformed (wire E_BAD_REQUEST).

    CB2 r2 (rin M1): request-SHAPE validation failures (unknown channel,
    missing symbol, non-positive volume, bad side, invalid position_id,
    unsupported/unverifiable symbol) must be distinguishable on the wire
    from session-state failures. Consumers must be able to tell "fix my
    request" (E_BAD_REQUEST — config-shaped, human-required, exit 2)
    from "session down, retry later" (E_NOT_CONNECTED — transient, exit 3).
    """

    code = "E_BAD_REQUEST"


class WrongSideSLRefused(BrokerBadRequestError):
    """Amend refused by the protective-side gate (card 0afb8779): the
    request is well-formed, but the SL/TP would sit on the LOSING side of
    the current ref price (buy: sl < ref, tp > ref; sell: sl > ref,
    tp < ref). Structured, NOT free-text: the wire envelope carries
    ``E_WRONG_SIDE`` so the ladder can classify a price-side refusal and
    back off until a fresh ref price permits the level (or the back-off
    timer elapses) instead of retrying every tick."""

    code = "E_WRONG_SIDE"


class BrokerNotConnectedError(BrokerError):
    """Broker-side: the cTrader session is not operational for this request.

    Fail-closed positions semantics: a non-operational session produces an
    explicit error envelope, never a fabricated/stale snapshot.
    """

    code = "E_NOT_CONNECTED"


class BrokerOwnershipError(BrokerError):
    """A second process tried to become the cTrader session owner.

    AC-2 enforcement point (server-wide): the ownership flock is the
    machine-checked invariant that exactly ONE process on this server owns
    the outbound cTrader session.
    """

    code = "E_OWNERSHIP"
