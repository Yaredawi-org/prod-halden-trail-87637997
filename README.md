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
    └── mold.json   # written by harness at build time
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, and `completed_actions` across restarts and blue-green `v1 -> v2` swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
The process reads newline-delimited JSON-RPC requests from `stdin` and writes single-line JSON responses to `stdout` (flushed after every write). Debug logs go to `stderr`.

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": string, "virtual_now": string (ISO-8601), "payload": object }`

### Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | New hardware purchase request or equipment loan request |
| `approval.decided` | Human approval decision for a pending purchase |
| `schedule.overdue_check` | Daily scheduled job to flag overdue equipment loans |

### Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Send a reply to a ticket |
| `helpdesk_note` | yes | Add an internal note to a ticket |
| `helpdesk_set_status` | yes | Set ticket status (solved, waiting_on_customer, with_person) |
| `assets_assign_loan` | yes | Assign an equipment loan (max 14 days) |
| `loans_list_active` | no | List active equipment loans (read-only) |
| `teamchat_request_approval` | yes | Request human approval in #it-ops |
| `teamchat_post` | yes | Post an alert message to a team chat channel |

### Rules
| Rule ID | Title | Description |
|-------|-------|-------------|
| R1 | Hardware Purchase Approval | Any hardware purchase request strictly above $300 requires approval via `teamchat_request_approval` in #it-ops before provisioning; return `status="deferred"`. Requests at or below $300 do not require approval. |
| R2 | Equipment Loan Duration and Overdue Check | Standard equipment loans last 14 days (`due_date = virtual_now date + 14`). On `schedule.overdue_check`, call `loans_list_active` and flag any loan where `virtual_now date > due_date` (or days since checkout > 14) via `teamchat_post` to #it-ops. |
| R3 | Idempotent Mutations | Pass a unique deterministic `idempotency_key` (including `tool_name`) on every mutating tool call. Pass `null` for read-only calls like `loans_list_active`. |

### Policy Parameters
| Parameter | Value | Description |
|-----------|-------|-------------|
| `test_mode_only` | true | Harness test mode flag |
| `idempotency_required` | true | Enforce unique idempotency keys |
| `window_days` | 14 | Equipment loan duration in days |
| `approval_limit_usd` | 300.0 | Purchase approval threshold (strictly above) |
| `approval_channel` | #it-ops | Channel for approval requests and overdue alerts |
| `reply_signature` | IT Ops Support | Signature appended to ticket replies |
