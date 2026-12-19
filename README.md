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
    ├── app.py          # main entrypoint (stdio JSON-RPC server)
    └── mold.json       # written by harness at runtime
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON file for persisting `processed_events`, `pending_approvals`, `completed_actions`, and `monotonic_counter` across restarts and blue-green swaps. If unset, state is kept in memory for the process lifetime.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: newline-delimited JSON-RPC requests (`{"id":..., "method":..., "params":...}`)
- **stdout**: single-line JSON-RPC responses only (flush after each write)
- **stderr**: debug logs

### Methods
- `health` → `{"ok": true, "version": "v1"}`
- `deliver` with `params: { "kind": string, "virtual_now": ISO-8601, "payload": object }`

## Supported `event_kinds`
| Kind | Description |
|------|-------------|
| `ticket.created` | New hardware purchase or equipment loan request |
| `approval.decided` | Human approval decision for a pending purchase |
| `schedule.overdue_check` | Daily cron to flag overdue equipment loans |

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Send reply to ticket with policy signature |
| `helpdesk_note` | yes | Add internal note to ticket |
| `helpdesk_set_status` | yes | Set ticket status (solved/waiting_on_customer/with_person) |
| `assets_assign_loan` | yes | Assign equipment loan (max 14 days) |
| `loans_list_active` | no | List active loans (read-only) |
| `teamchat_request_approval` | yes | Request approval in #it-ops, returns `approval_id` |
| `teamchat_post` | yes | Post alert to team channel |

## Rules
| Rule | Title | Description |
|------|-------|-------------|
| R1 | Hardware Purchase Approval | Purchases > $300 require approval via `teamchat_request_approval` in #it-ops; ≤ $300 auto-approved |
| R2 | Equipment Loan Duration & Overdue Check | Loans last 14 days; `schedule.overdue_check` calls `loans_list_active` and posts overdue alerts to #it-ops |
| R3 | Idempotent Mutations | Every mutating `world.call` includes a unique deterministic `idempotency_key` (includes tool_name); read-only calls use `null` |

## Policy Parameters
| Param | Value | Description |
|-------|-------|-------------|
| `test_mode_only` | true | Harness-only flag |
| `idempotency_required` | true | Enforce unique idempotency keys |
| `window_days` | 14 | Loan duration in days |
| `approval_limit_usd` | 300.0 | Strict threshold for purchase approval |
| `approval_channel` | #it-ops | Channel for approval requests and overdue alerts |
| `reply_signature` | IT Ops Support | Signature appended to ticket replies |
