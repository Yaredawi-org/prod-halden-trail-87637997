# Changelog

## v1
- Initial implementation matching mock_world_server.py
- Hardware purchase approvals (>$300 require #it-ops approval)
- 14-day equipment loans with daily overdue checks
- Idempotent mutations with unique keys per tool
- State persistence via RUNTIME_STATE_PATH or in-memory
