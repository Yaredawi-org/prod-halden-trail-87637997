# prod-halden-trail-87637997 v1

**Client:** Local IT Ops

**Summary:** Handle IT hardware purchase requests (requiring #it-ops approval strictly above $300) and 14-day equipment loans with daily schedule.overdue_check alerts in #it-ops, passing a unique idempotency_key on every mutating call.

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
    ├── app.py
    └── mold.json (written by harness)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`{"id": "...", "method": "health|deliver", "params": {...}}`)
- **stdout**: newline-delimited JSON-RPC responses (`{"id": "...", "result": {...}}` or `{"id": "...", "error": "..."}`)
- Flush after every write. Debug logs go to stderr.

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: {kind, virtual_now, payload}` → `{"status": "handled|deferred|rejected", "summary": "... (R1,R2) under v1"}`

## Supported `event_kinds`
- `ticket.created` — hardware purchase or equipment loan request
- `approval.decided` — human approval response for purchases > $300
- `schedule.overdue_check` — daily job to flag overdue equipment loans

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Send reply to ticket with policy signature |
| `helpdesk_note` | yes | Add internal note to ticket |
| `helpdesk_set_status` | yes | Set ticket status (solved/waiting_on_customer/with_person) |
| `assets_assign_loan` | yes | Assign equipment loan (max 14 days) |
| `loans_list_active` | no | List active loans (read-only) |
| `teamchat_request_approval` | yes | Request approval in #it-ops, returns `approval_id` |
| `teamchat_post` | yes | Post alert to #it-ops channel |

## Rules
| Rule | Description |
|------|-------------|
| R1 | Hardware purchase > $300 requires approval via `teamchat_request_approval`; ≤ $300 auto-approved |
| R2 | Equipment loans last 14 days; `schedule.overdue_check` flags overdue loans via `teamchat_post` to #it-ops |
| R3 | Unique deterministic `idempotency_key` (including tool_name) on every mutating call; `null` for read-only |

## Policy Parameters
- `approval_limit_usd`: 300.0
- `window_days`: 14
- `approval_channel`: "#it-ops"
- `reply_signature`: "IT Ops Support"
- `idempotency_required`: true
- `test_mode_only`: true
