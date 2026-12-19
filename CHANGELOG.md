# Changelog

## v1
- Initial implementation matching mock_world_server.py specification
- Hardware purchase approval (>$300) via teamchat_request_approval
- 14-day equipment loans with assets_assign_loan
- Daily overdue checks via schedule.overdue_check → loans_list_active → teamchat_post
- Deterministic idempotency keys on all mutating calls
- State persistence via RUNTIME_STATE_PATH
