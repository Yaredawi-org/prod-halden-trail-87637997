# Changelog

## v1
- Initial implementation matching mock_world_server.py specification
- Hardware purchase approval workflow (R1) with $300 threshold
- Equipment loan assignment with 14-day window (R2)
- Daily overdue check with #it-ops alerts (R2)
- Deterministic idempotency keys for all mutating calls (R3)
- State persistence via RUNTIME_STATE_PATH for blue-green swaps
- Structured-first request classification
- Virtual-time date handling with ISO-8601 and date-only support
