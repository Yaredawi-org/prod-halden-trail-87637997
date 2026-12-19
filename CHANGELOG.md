# Changelog

## v1
- Initial implementation: IT Ops hardware purchase approvals (strictly above $300) and 14-day equipment loans with daily overdue checks in #it-ops.
- Deterministic idempotency keys including tool_name on every mutating call.
- Virtual-time scheduling; state persistence via RUNTIME_STATE_PATH.
