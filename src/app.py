import sys
import json
import os
import re
import hashlib
from datetime import datetime, date, timedelta
from pathlib import Path

def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)

def load_state(mold):
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path:
        p = Path(state_path)
        if p.exists():
            try:
                with p.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}

def save_state(state):
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if not state_path:
        return
    p = Path(state_path)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, separators=(',', ':'))
    tmp.replace(p)

def parse_virtual_now(virtual_now: str) -> date:
    try:
        dt = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        return date.today()

def extract_amount(payload: dict) -> float | None:
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    subject = payload.get("subject", "") or ""
    body = payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or ""
    text = subject + " " + body
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None

def has_loan_fields(payload: dict) -> bool:
    return bool(payload.get("asset_id") and payload.get("user_id"))

def make_idempotency_key(tool_name: str, *parts: str) -> str:
    s = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(s.encode()).hexdigest()[:32]

def world_call(tool_name: str, arguments: dict, idempotency_key: str | None):
    req = {
        "id": make_idempotency_key("wc", tool_name, idempotency_key or ""),
        "method": "world.call",
        "params": {"tool_name": tool_name, "arguments": arguments}
    }
    if idempotency_key is not None:
        req["params"]["idempotency_key"] = idempotency_key
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})

def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    window_days = int(policy.get("window_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": f"Missing ticket_id ({mold['version']})"}
    amount = extract_amount(payload)
    if amount is not None and amount > approval_limit:
        summary_text = f"Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit"
        idem = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
        result = world_call("teamchat_request_approval", {
            "channel": approval_channel,
            "ticket_id": ticket_id,
            "amount": amount,
            "summary": summary_text
        }, idem)
        if "error" in result or "approval_id" not in result:
            err = result.get("error", "no approval_id")
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Approval request failed: {err}. {signature}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
            return {"status": "rejected", "summary": f"Approval request failed: {err} (R1) under {mold['version']}"}
        approval_id = result["approval_id"]
        state["pending_approvals"][approval_id] = {
            "ticket_id": ticket_id,
            "amount": amount,
            "action": "approve_purchase",
            "virtual_now": virtual_now
        }
        save_state(state)
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your request (${amount:.2f}) requires approval in {approval_channel}. We'll update you once a decision is made. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_pending"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "waiting_on_customer"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
        return {"status": "deferred", "summary": f"Purchase approval requested (${amount:.2f} > ${approval_limit:.2f}) (R1) under {mold['version']}"}
    elif has_loan_fields(payload):
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id")
        vdate = parse_virtual_now(virtual_now)
        due_date = (vdate + timedelta(days=window_days)).isoformat()
        idem = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, due_date)
        result = world_call("assets_assign_loan", {
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": user_id,
            "checkout_date": vdate.isoformat(),
            "due_date": due_date
        }, idem)
        if "error" in result:
            return {"status": "rejected", "summary": f"Loan assignment failed: {result['error']} (R2) under {mold['version']}"}
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Equipment loan assigned: asset {asset_id} checked out to {user_id}, due {due_date}. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under {mold['version']}"}
    elif amount is not None and amount <= approval_limit:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Purchase auto-approved (${amount:.2f} <= ${approval_limit:.2f}) (R1) under {mold['version']}"}
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Please provide a purchase amount or loan details (asset_id and user_id). {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "need_info"))
        return {"status": "rejected", "summary": f"Missing amount or loan fields (R1/R2) under {mold['version']}"}

def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id ({mold['version']})"}
    event_id = payload.get("event_id") or f"approval_{approval_id}_{payload.get('decision','')}"
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval event (R3) under {mold['version']}"}
    approved = False
    if isinstance(payload.get("approved"), bool):
        approved = payload["approved"]
    else:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown or already processed approval_id (R3) under {mold['version']}"}
    ticket_id = pending.get("ticket_id")
    signature = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    if approved and pending.get("action") == "approve_purchase":
        amount = pending.get("amount", 0)
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your purchase request (${amount:.2f}) has been approved. Proceeding with provisioning. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "approved"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        state["completed_actions"][approval_id] = {"action": "approve_purchase", "ticket_id": ticket_id}
        save_state(state)
        state["processed_events"].append(event_id)
        save_state(state)
        return {"status": "handled", "summary": f"Purchase approved and provisioned (R1) under {mold['version']}"}
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your purchase request has been declined. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "declined"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        state["completed_actions"][approval_id] = {"action": "decline_purchase", "ticket_id": ticket_id}
        save_state(state)
        state["processed_events"].append(event_id)
        save_state(state)
        return {"status": "handled", "summary": f"Purchase declined (R1) under {mold['version']}"}

def handle_schedule_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    window_days = int(policy.get("window_days", 14))
    channel = policy.get("approval_channel", "#it-ops")
    vdate = parse_virtual_now(virtual_now)
    result = world_call("loans_list_active", {}, None)
    if "error" in result:
        return {"status": "rejected", "summary": f"Failed to list loans: {result['error']} (R2) under {mold['version']}"}
    loans = result.get("loans") or result.get("records") or result.get("items") or []
    overdue_count = 0
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId")
        user_id = loan.get("user_id") or loan.get("userId")
        loan_id = loan.get("id") or loan.get("loan_id")
        is_overdue = False
        if due_str:
            try:
                due_date = date.fromisoformat(due_str)
                if vdate > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = date.fromisoformat(checkout_str)
                if (vdate - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE: Loan {loan_id or 'unknown'} - asset {asset_id} checked out to {user_id} is overdue (due {due_str or 'unknown'})."
            world_call("teamchat_post", {"channel": channel, "message": msg}, make_idempotency_key("teamchat_post", channel, str(loan_id), due_str or ""))
    return {"status": "handled", "summary": f"Overdue check complete: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"}

def main():
    mold = load_mold()
    state = load_state(mold)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": mold["version"]}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} ({mold['version']})"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        event_id = payload.get("event_id") or f"{kind}_{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]}"
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event (R3) under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                result = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} ({mold['version']})"}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Handler error: {e} ({mold['version']})"}
        if result.get("status") in ("handled", "deferred"):
            state["processed_events"].append(event_id)
            save_state(state)
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
