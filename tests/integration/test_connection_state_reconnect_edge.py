"""Regression tests for the parked-state → RECONNECTING recovery edges.

Covers the 2026-11-02 17:55:48Z wave-5 demo engine incident (card 517a2701):
a clean cTrader TCP disconnect (twisted ``ConnectionDone``) delivered while
the machine sat in DISCONNECTED was REJECTED — "Rejected state transition:
disconnected → reconnecting (reason: disconnected: [Failure instance: …
ConnectionDone: Connection was closed cleanly])" — the same "state fights
itself" class as the 2026-07-03 FAILED-sticky bug fixed in
``tests/integration/test_connection_state_recovery.py``.

Fix under test (connection_state.py ``_VALID_TRANSITIONS``):
  - DISCONNECTED → RECONNECTING (the incident edge; clean-disconnect
    reconnect)
  - CONNECTING → RECONNECTING (sibling: mid-handshake drop)
  - SUSPENDED → RECONNECTING (sibling: heartbeat timeout / drop while
    suspended — ``connection.py`` ``_check_heartbeat`` does not skip
    SUSPENDED)

Test areas:
  1. Transition matrix: the three new edges are valid; negative controls
     keep neighbouring invalid transitions invalid; self-transition
     invariant for all states; sweep reads the live table and fails loudly
     on an empty table (no vacuous green).
  2. Regression: the exact 17:55:48Z sequence (AUTHENTICATED → explicit
     disconnect → DISCONNECTED → RECONNECTING on clean close) must
     transition, not reject — then the full recovery ladder completes.
  3. Rejection semantics preserved: rejected transition returns False,
     leaves state unchanged, fires no callbacks; accepted non-self
     transition fires exactly one callback.
"""

import sys
import unittest

# Ensure the source path is available
sys.path.insert(0, "src/forex_bot")

from adapters.ctrader.connection_state import (  # noqa: I001
    ConnectionState,
    ConnectionStateManager,
    _VALID_TRANSITIONS,
    is_valid_transition,
)


class TestReconnectEdgeTransitionMatrix(unittest.TestCase):
    """Transition-matrix coverage for the new parked-state recovery edges."""

    def test_table_not_empty_negative_control(self):
        """The sweep below reads the live table; an empty table must fail
        loudly here rather than let the matrix tests pass vacuously."""
        self.assertGreater(
            len(_VALID_TRANSITIONS),
            0,
            "_VALID_TRANSITIONS is empty — transition matrix tests are vacuous",
        )

    def test_disconnected_to_reconnecting_valid(self):
        """DISCONNECTED → RECONNECTING must be allowed (card 517a2701 edge)."""
        self.assertTrue(
            is_valid_transition(ConnectionState.DISCONNECTED, ConnectionState.RECONNECTING),
            "DISCONNECTED → RECONNECTING should be a valid transition",
        )

    def test_connecting_to_reconnecting_valid(self):
        """CONNECTING → RECONNECTING must be allowed (mid-handshake drop)."""
        self.assertTrue(
            is_valid_transition(ConnectionState.CONNECTING, ConnectionState.RECONNECTING),
            "CONNECTING → RECONNECTING should be a valid transition",
        )

    def test_suspended_to_reconnecting_valid(self):
        """SUSPENDED → RECONNECTING must be allowed (heartbeat timeout path)."""
        self.assertTrue(
            is_valid_transition(ConnectionState.SUSPENDED, ConnectionState.RECONNECTING),
            "SUSPENDED → RECONNECTING should be a valid transition",
        )

    def test_new_edges_present_in_live_table(self):
        """The three edges must be present in the live table itself, not just
        via is_valid_transition's default-False lookup path."""
        for src, dst in (
            (ConnectionState.DISCONNECTED, ConnectionState.RECONNECTING),
            (ConnectionState.CONNECTING, ConnectionState.RECONNECTING),
            (ConnectionState.SUSPENDED, ConnectionState.RECONNECTING),
        ):
            self.assertIs(
                _VALID_TRANSITIONS.get((src, dst)),
                True,
                f"({src.value}, {dst.value}) must be an explicit True row in _VALID_TRANSITIONS",
            )

    def test_negative_controls_disconnected_stays_restricted(self):
        """Adding the reconnect edge must not legitimise direct recovery
        jumps out of DISCONNECTED that bypass the connect lifecycle."""
        self.assertFalse(
            is_valid_transition(ConnectionState.DISCONNECTED, ConnectionState.AUTHENTICATED),
            "DISCONNECTED → AUTHENTICATED must stay invalid",
        )
        self.assertFalse(
            is_valid_transition(ConnectionState.DISCONNECTED, ConnectionState.CONNECTED),
            "DISCONNECTED → CONNECTED must stay invalid",
        )
        self.assertFalse(
            is_valid_transition(ConnectionState.DISCONNECTED, ConnectionState.DEGRADED),
            "DISCONNECTED → DEGRADED must stay invalid",
        )

    def test_preexisting_edges_unchanged(self):
        """Pre-existing edges that surround the fix must be untouched."""
        self.assertTrue(
            is_valid_transition(ConnectionState.DISCONNECTED, ConnectionState.CONNECTING),
            "DISCONNECTED → CONNECTING must remain valid (pre-existing)",
        )
        self.assertTrue(
            is_valid_transition(ConnectionState.CONNECTING, ConnectionState.CONNECTED),
            "CONNECTING → CONNECTED must remain valid (pre-existing)",
        )
        self.assertTrue(
            is_valid_transition(ConnectionState.RECONNECTING, ConnectionState.CONNECTING),
            "RECONNECTING → CONNECTING must remain valid (backoff drive)",
        )
        self.assertFalse(
            is_valid_transition(ConnectionState.CONNECTED, ConnectionState.SUBSCRIBING),
            "unrelated control: CONNECTED → SUBSCRIBING must stay invalid",
        )

    def test_self_transition_invariant_all_states(self):
        """Every state self-transitions validly (idempotent no-op rows)."""
        for state in ConnectionState:
            self.assertTrue(
                is_valid_transition(state, state),
                f"self-transition {state.value} → {state.value} must be valid",
            )


class TestCleanDisconnectReconnectRegression(unittest.TestCase):
    """Reproduce the 2026-11-02 17:55:48Z wave-5 sequence end to end.

    Log sequence (logs/wave5_demo_paper/runner.log line 271):
      17:55:48,709  Shutdown signal received (sig=15)
      17:55:48,710  State transition: authenticated → disconnected
                    (reason: explicit_disconnect)
      17:55:48,793  Disconnected from demo.ctraderapi.com:5035:
                    ConnectionDone — "Connection was closed cleanly."
      17:55:48,794  Rejected state transition: disconnected → reconnecting
                    (reason: disconnected: [Failure instance: …])
    """

    def setUp(self):
        self.sm = ConnectionStateManager(name="spot_feed")
        self.callbacks = []
        self.sm.on_state_change(
            lambda old, new, reason, meta: self.callbacks.append((old, new, reason))
        )

    def test_1755_sequence_disconnect_after_explicit_disconnect_transitions(self):
        """The exact incident: explicit_disconnect parks DISCONNECTED, then the
        late clean-close callback targets RECONNECTING — must be accepted."""
        self.sm._state = ConnectionState.AUTHENTICATED

        # Shutdown path: explicit_disconnect
        self.assertTrue(
            self.sm.transition_to(ConnectionState.DISCONNECTED, reason="explicit_disconnect")
        )
        self.assertEqual(self.sm.state, ConnectionState.DISCONNECTED)
        self.callbacks.clear()

        # Late clean TCP close (twisted ConnectionDone), mirroring
        # CTraderConnection._handle_disconnected's unconditional target.
        clean_close_reason = (
            "disconnected: [Failure instance: Traceback (failure with no frames): "
            "<class 'twisted.internet.error.ConnectionDone'>: "
            "Connection was closed cleanly.]"
        )
        accepted = self.sm.transition_to(
            ConnectionState.RECONNECTING,
            reason=clean_close_reason,
        )
        self.assertTrue(
            accepted,
            "disconnected → reconnecting was REJECTED at 2026-11-02 17:55:48Z — "
            "the reconnect edge must accept it now",
        )
        self.assertEqual(self.sm.state, ConnectionState.RECONNECTING)
        self.assertEqual(len(self.callbacks), 1)
        old, new, reason = self.callbacks[0]
        self.assertEqual(old, ConnectionState.DISCONNECTED)
        self.assertEqual(new, ConnectionState.RECONNECTING)
        self.assertIn("ConnectionDone", reason)

    def test_1755_sequence_full_recovery_ladder_completes(self):
        """After the accepted reconnect edge, the recovery ladder completes:
        RECONNECTING → CONNECTING → CONNECTED → APP_AUTH → ACCT_AUTH →
        AUTHENTICATED (attempt_reconnect's drive path)."""
        self.sm._state = ConnectionState.DISCONNECTED

        self.assertTrue(self.sm.transition_to(ConnectionState.RECONNECTING, reason="disconnected: ConnectionDone"))
        self.assertTrue(self.sm.transition_to(ConnectionState.CONNECTING, reason="backoff_done"))
        self.assertTrue(self.sm.transition_to(ConnectionState.CONNECTED, reason="tcp_connected"))
        self.assertTrue(self.sm.transition_to(ConnectionState.APP_AUTHENTICATING, reason="app_auth_sending"))
        self.assertTrue(self.sm.transition_to(ConnectionState.ACCT_AUTHENTICATING, reason="acct_auth_sending"))
        self.assertTrue(self.sm.transition_to(ConnectionState.AUTHENTICATED, reason="initial_auth_complete"))
        self.assertTrue(self.sm.is_operational)

    def test_reconnect_exhaustion_still_lands_failed(self):
        """With the new edge, exhaustion must still be reachable:
        DISCONNECTED → RECONNECTING → FAILED (reconnect_exhausted)."""
        self.sm._state = ConnectionState.DISCONNECTED
        self.assertTrue(self.sm.transition_to(ConnectionState.RECONNECTING, reason="disconnected: ConnectionDone"))
        self.assertTrue(
            self.sm.transition_to(ConnectionState.FAILED, reason="reconnect_exhausted")
        )
        self.assertTrue(self.sm.is_failed)


class TestSiblingParkedStateReconnects(unittest.TestCase):
    """Sibling findings from the caller audit (card 517a2701): the other
    parked states with unconditional RECONNECTING targets."""

    def test_mid_handshake_drop_from_connecting(self):
        """TCP dies mid-handshake: CONNECTING → RECONNECTING is accepted."""
        sm = ConnectionStateManager(name="mid_handshake")
        sm._state = ConnectionState.CONNECTING
        self.assertTrue(
            sm.transition_to(ConnectionState.RECONNECTING, reason="disconnected: ConnectionLost"),
            "CONNECTING → RECONNECTING must be accepted on a mid-handshake drop",
        )
        self.assertEqual(sm.state, ConnectionState.RECONNECTING)

    def test_heartbeat_timeout_while_suspended(self):
        """connection.py _check_heartbeat does not skip SUSPENDED, so the
        heartbeat-timeout target must be accepted from SUSPENDED."""
        sm = ConnectionStateManager(name="suspended_feed")
        sm._state = ConnectionState.SUSPENDED
        self.assertTrue(
            sm.transition_to(ConnectionState.RECONNECTING, reason="heartbeat_timeout:65s"),
            "SUSPENDED → RECONNECTING must be accepted on heartbeat timeout",
        )
        self.assertEqual(sm.state, ConnectionState.RECONNECTING)

    def test_tcp_drop_while_suspended(self):
        """A TCP drop during suspension also routes through
        _handle_disconnected's unconditional target."""
        sm = ConnectionStateManager(name="suspended_feed")
        sm._state = ConnectionState.SUSPENDED
        self.assertTrue(
            sm.transition_to(ConnectionState.RECONNECTING, reason="disconnected: ConnectionDone"),
        )


class TestRejectionSemanticsPreserved(unittest.TestCase):
    """The fix must not change rejection behaviour for still-invalid edges."""

    def setUp(self):
        self.sm = ConnectionStateManager(name="reject_checks")
        self.callbacks = []
        self.sm.on_state_change(
            lambda old, new, reason, meta: self.callbacks.append((old, new))
        )

    def test_rejected_transition_returns_false_no_state_change_no_callback(self):
        self.sm._state = ConnectionState.DISCONNECTED
        self.callbacks.clear()

        accepted = self.sm.transition_to(
            ConnectionState.AUTHENTICATED, reason="bypass_attempt"
        )
        self.assertFalse(accepted, "DISCONNECTED → AUTHENTICATED must stay rejected")
        self.assertEqual(self.sm.state, ConnectionState.DISCONNECTED)
        self.assertEqual(self.callbacks, [], "rejected transition must fire no callbacks")

    def test_self_transition_returns_true_without_callback(self):
        self.sm._state = ConnectionState.RECONNECTING
        self.callbacks.clear()

        accepted = self.sm.transition_to(ConnectionState.RECONNECTING, reason="idempotent_retry")
        self.assertTrue(accepted, "self-transition must be accepted (idempotent)")
        self.assertEqual(self.sm.state, ConnectionState.RECONNECTING)
        self.assertEqual(self.callbacks, [], "self-transition must fire no callbacks")


if __name__ == "__main__":
    unittest.main()
