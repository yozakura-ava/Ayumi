# Postmortem

## m5-rework-r4
Shared the cold symbol-lot resolve Condition and state on each order API, preserving order_api._lock; added production-wiring, warm-read, cold single-flight, and fail-closed coverage.
