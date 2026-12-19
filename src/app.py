import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)

MOLD = load_mold()
VERSION = MOLD["version"]
POLICY = MOLD.get("policy_params", {})
WINDOW_DAYS = int(POLICY.get("window_days", 14))
APPROVAL_LIMIT = float(POLICY.get("approval_limit_usd", 300.0))
APPROVAL_CHANNEL = POLICY.get("approval_channel", "#it-ops")
REPLY_SIGNATURE = POLICY.get("reply_signature", "IT Ops Support")

STATE_PATH = os.environ.get("RUNTIME_STATE_PATH")

def load_state():
    if STATE_PATH and os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}

def save_state(state):
    if not STATE_PATH:
        return
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(',', ':'))
    os.replace(tmp, STATE_PATH)

def parse_virtual_now(vnow: str):
    if not vnow:
        return None
    s = vnow.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None

def extract_amount(payload: dict):
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    text = " ".join([str(payload.get("subject", "")), str(payload.get("message", ""))])
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except Exception:
            pass
    return None

def make_idempotency_key(tool_name: str, *parts) -> str:
    base = "|".join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(base.encode()).hexdigest()[:64]

def world_call(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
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

def handle_ticket_created(payload: dict, virtual_now: datetime.datetime, state: dict):
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": f"Missing ticket_id (v{VERSION})"}
    
    amount = extract_amount(payload)
    subject = str(payload.get("subject", "")).lower()
    message = str(payload.get("message", "")).lower()
    text = subject + " " + message
    
    is_purchase = any(kw in text for kw in ("purchase", "buy", "order", "procure", "hardware", "equipment", "laptop", "monitor", "desktop", "server", "device", "accessory"))
    is_loan = any(kw in text for kw in ("loan", "borrow", "checkout", "lend", "temporary", "short-term", "short term"))
    
    if is_purchase and amount is not None:
        if amount > APPROVAL_LIMIT:
            summary = f"Hardware purchase request ${amount:.2f} exceeds ${APPROVAL_LIMIT:.2f} limit"
            result = world_call("teamchat_request_approval", {
                "channel": APPROVAL_CHANNEL,
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary
            }, make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}"))
            
            if "error" in result or "approval_id" not in result:
                world_call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Approval request failed: {result.get('error', 'no approval_id')}. {REPLY_SIGNATURE}"
                }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                return {"status": "rejected", "summary": f"Approval request failed (R1) under v{VERSION}"}
            
            approval_id = result["approval_id"]
            state["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary
            }
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request (${amount:.2f}) requires approval in {APPROVAL_CHANNEL}. We'll update you once a decision is made. {REPLY_SIGNATURE}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_requested"))
            world_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer"
            }, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
            return {"status": "deferred", "summary": f"Purchase approval requested (R1) under v{VERSION}"}
        else:
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${APPROVAL_LIMIT:.2f}). Proceeding with provisioning. {REPLY_SIGNATURE}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
            world_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "solved"
            }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return {"status": "handled", "summary": f"Purchase auto-approved (R1) under v{VERSION}"}
    
    elif is_loan:
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id") or payload.get("requester_id")
        if not asset_id or not user_id:
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Equipment loan request missing asset_id or user_id. {REPLY_SIGNATURE}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "missing_loan_fields"))
            return {"status": "rejected", "summary": f"Loan request missing fields (R2) under v{VERSION}"}
        
        checkout_date = virtual_now.date().isoformat()
        due_date = (virtual_now.date() + datetime.timedelta(days=WINDOW_DAYS)).isoformat()
        
        result = world_call("assets_assign_loan", {
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": user_id,
            "checkout_date": checkout_date,
            "due_date": due_date
        }, make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date))
        
        if "error" in result:
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Failed to assign loan: {result['error']}. {REPLY_SIGNATURE}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed"))
            return {"status": "rejected", "summary": f"Loan assignment failed (R2) under v{VERSION}"}
        
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Equipment loan assigned: asset {asset_id} checked out until {due_date} ({WINDOW_DAYS} days). {REPLY_SIGNATURE}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Equipment loan assigned for {WINDOW_DAYS} days (R2) under v{VERSION}"}
    
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Request received. Please clarify if this is a hardware purchase or equipment loan. {REPLY_SIGNATURE}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "clarification"))
        return {"status": "handled", "summary": f"Clarification requested (R1/R2) under v{VERSION}"}

def handle_approval_decided(payload: dict, state: dict):
    approval_id = payload.get("approval_id") or payload.get("id")
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id (v{VERSION})"}
    
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = (decision == "approved")
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown or already processed approval_id (v{VERSION})"}
    
    ticket_id = pending.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": f"Pending approval missing ticket_id (v{VERSION})"}
    
    if approved:
        if pending["type"] == "purchase":
            amount = pending.get("amount", 0)
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request (${amount:.2f}) has been approved. Proceeding with provisioning. {REPLY_SIGNATURE}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "approved"))
            world_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "solved"
            }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return {"status": "handled", "summary": f"Purchase approved and provisioned (R1) under v{VERSION}"}
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request was not approved. {REPLY_SIGNATURE}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "rejected"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Purchase rejected (R1) under v{VERSION}"}

def handle_overdue_check(virtual_now: datetime.datetime, state: dict):
    vnow_date = virtual_now.date()
    result = world_call("loans_list_active", {}, None)
    
    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items"):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
    
    overdue_count = 0
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId")
        user_id = loan.get(\