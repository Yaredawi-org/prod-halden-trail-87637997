# IT Ops Policy Engine

**Product ID:** `prod-halden-trail-87637997`  
**Version:** `v1`  
**Client:** Local IT Ops

## Summary
Handles IT hardware purchase requests (requiring `#it-ops` approval strictly above $300) and 14-day equipment loans with daily `schedule.overdue_check` alerts in `#it-ops`. Every mutating call passes a unique `idempotency_key`.

## Repository Layout
```
.
├── src/
│   ├── app.py          # Main entrypoint (JSON-RPC server)
│   ├── __init__.py     # Empty package marker
│   └── mold.json       # Injected by harness (policy config)
├── pyproject.toml      # PEP 621 metadata
├── Makefile            # check / run targets
├── README.md           # This file
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
└── CHANGELOG.md
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file. If set, state is reloaded before each delivery and saved atomically (enables blue-green `v1`→`v2` swaps). If unset, state is kept in-memory across deliveries (never reset per delivery).

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests
- **stdout**: single-line JSON-RPC responses (flushed after each write)
- **stderr**: debug/error logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{"status": "handled"|"deferred"|"rejected", "summary": "... (R1) under v1"}`

## Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | New hardware purchase request or equipment loan request |
| `approval.decided` | Human approval decision for a pending purchase |
| `schedule.overdue_check` | Daily cron to flag overdue equipment loans |

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | ✅ | Send reply to ticket (includes policy signature) |
| `helpdesk_note` | ✅ | Add internal note to ticket |
| `helpdesk_set_status` | ✅ | Set ticket status (solved/waiting_on_customer/with_person) |
| `assets_assign_loan` | ✅ | Assign equipment loan (max 14 days) |
| `loans_list_active` | ❌ | List active loans (read-only, `idempotency_key: null`) |
| `teamchat_request_approval` | ✅ | Request approval in `#it-ops`, returns `approval_id` |
| `teamchat_post` | ✅ | Post alert to team chat channel |

## Rules
| Rule | Title | Description |
|------|-------|-------------|
| R1 | Hardware Purchase Approval | Requests > $300 require approval via `teamchat_request_approval`; ≤ $300 auto-acknowledged |
| R2 | Equipment Loan Duration & Overdue Check | Loans last 14 days; `schedule.overdue_check` flags overdue loans via `teamchat_post` to `#it-ops` |
| R3 | Idempotent Mutations | Every mutating call gets unique `idempotency_key` (includes tool name); read calls use `null` |

## Policy Parameters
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
