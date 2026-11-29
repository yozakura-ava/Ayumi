"""``python3 -m ctrader_broker`` — run the connection broker service.

See service.main() for flags; see deploy/systemd/ayumi-ctrader-broker.service
for the production unit and docs/runbooks/ctrader-broker-runbook.md for ops.
"""

from ctrader_broker.service import main

if __name__ == "__main__":
    raise SystemExit(main())
