# IT Ops Hardware & Loan Policy Engine

**Product ID:** `prod-halden-trail-87637997`  
**Version:** `v1`  
**Client:** Local IT Ops

## Summary
Handles IT hardware purchase requests (requiring `#it-ops` approval strictly above $300) and 14-day equipment loans with daily `schedule.overdue_check` alerts in `#it-ops`. Every mutating call carries a unique deterministic `idempotency_key`.

## Repository Layout
```
.
├── Makefile
├── README.md
├── CHANGELOG.md
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
├── pyproject.toml
└── src/
    ├── __init__.py
    ├── app.py          # Main entrypoint (policy engine + stdio JSON-RPC loop)
    └── mold.json       # Written by harness at build time
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to persist `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug logs only

### Methods
- `health` → `{ok: true, version: "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{status: "handled"|"deferred"|"rejected", summary: "... (R1) under v1"}`

### Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | Hardware purchase or equipment loan request |
| `approval.decided` | Human approval decision for pending purchase |
| `schedule.overdue_check` | Daily cron to flag overdue loans |

### Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | ✅ | Reply to ticket with policy signature |
| `helpdesk_note` | ✅ | Internal note on ticket |
| `helpdesk_set_status` | ✅ | Set ticket status |
| `assets_assign_loan` | ✅ | Assign 14-day equipment loan |
| `loans_list_active` | ❌ | List active loans (read-only) |
| `teamchat_request_approval` | ✅ | Request approval in `#it-ops` |
| `teamchat_post` | ✅ | Post alert to `#it-ops` |

### Rules
| Rule | Description |
|------|-------------|
| **R1** | Hardware purchase > $300 requires approval via `teamchat_request_approval`; ≤ $300 auto-approved |
| **R2** | Equipment loans last 14 days; `schedule.overdue_check` flags overdue loans via `teamchat_post` |
| **R3** | Every mutating call gets unique `idempotency_key` (includes tool name); read calls get `null` |

### Policy Parameters
```json
{
  "test_mode_only": true,
  "idempotency_required": true,
  "window_days": 14,
  "approval_limit_usd": 300.0,
  "approval_channel": "#it-ops",
  "reply_signature": "IT Ops Support"
}
```
