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
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}

def save_state(state):
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if not state_path:
        return
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, separators=(',', ':'))
    tmp.replace(p)

def parse_virtual_now(vnow_str):
    try:
        return datetime.fromisoformat(vnow_str.replace('Z', '+00:00'))
    except Exception:
        return datetime.now()

def extract_amount(payload):
    amt = payload.get("amount") or payload.get("amount_usd")
    if amt is not None:
        try:
            return float(amt)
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

def make_idempotency_key(tool_name, *parts):
    s = tool_name + "|" + "|".join(str(p) for p in parts)
    return hashlib.sha256(s.encode()).hexdigest()[:32]

def world_call(tool_name, arguments, idempotency_key):
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "no response from world"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json from world"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})

def handle_ticket_created(payload, virtual_now, mold, state):
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    window_days = int(policy.get("window_days", 14))
    
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id (R1) under " + mold["version"]}
    
    amount = extract_amount(payload)
    subject = payload.get("subject", "") or ""
    body = payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or ""
    text = (subject + " " + body).lower()
    
    is_purchase = any(kw in text for kw in ["purchase", "buy", "order", "procure", "request", "need", "hardware", "equipment", "laptop", "monitor", "dock", "mouse", "keyboard", "headset", "phone", "tablet", "printer", "scanner"])
    is_loan = any(kw in text for kw in ["loan", "borrow", "checkout", "check out", "lend", "temporary", "short-term", "short term"])
    
    if is_loan and not is_purchase:
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id") or payload.get("requester_id")
        if not asset_id or not user_id:
            reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"To process an equipment loan, I need the asset ID and your user ID. Please provide both.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "ask_asset_user"))
            return {"status": "handled", "summary": "Asked for asset_id and user_id for loan (R2) under " + mold["version"]}
        
        vnow_dt = parse_virtual_now(virtual_now)
        checkout_date = vnow_dt.date().isoformat()
        due_date = (vnow_dt.date() + timedelta(days=window_days)).isoformat()
        
        result = world_call("assets_assign_loan", {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": checkout_date, "due_date": due_date}, make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date, due_date))
        
        if "error" in result:
            return {"status": "rejected", "summary": f"Loan assignment failed: {result['error']} (R2) under " + mold["version"]}
        
        reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Equipment loan assigned. Asset {asset_id} checked out to {user_id} from {checkout_date} to {due_date} ({window_days} days).\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned", asset_id, user_id))
        
        return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under " + mold["version"]}
    
    if is_purchase or amount is not None:
        if amount is None:
            reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"I see a hardware purchase request but couldn't determine the amount. Please provide the estimated cost in USD.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "ask_amount"))
            return {"status": "handled", "summary": "Asked for purchase amount (R1) under " + mold["version"]}
        
        if amount > approval_limit:
            summary_text = f"Hardware purchase request: ${amount:.2f} (exceeds ${approval_limit:.2f} limit)"
            approval = world_call("teamchat_request_approval", {"channel": channel, "ticket_id": ticket_id, "amount": amount, "summary": summary_text}, make_idempotency_key("teamchat_request_approval", ticket_id, amount, summary_text))
            
            if "error" in approval or "approval_id" not in approval:
                err = approval.get("error", "no approval_id returned")
                reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval request failed: {err}. Please try again later.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                return {"status": "rejected", "summary": f"Approval request failed: {err} (R1) under " + mold["version"]}
            
            approval_id = approval["approval_id"]
            state["pending_approvals"][approval_id] = {"ticket_id": ticket_id, "amount": amount, "action": "purchase_approved", "virtual_now": virtual_now}
            save_state(state)
            
            reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) exceeds the ${approval_limit:.2f} auto-approval limit. I've requested approval in {channel}. I'll update you once a decision is made.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_requested", approval_id))
            
            return {"status": "deferred", "summary": f"Purchase ${amount:.2f} > ${approval_limit:.2f}, approval requested (R1) under " + mold["version"]}
        else:
            reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) is within the ${approval_limit:.2f} auto-approval limit. Proceeding with provisioning.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved", amount))
            
            return {"status": "handled", "summary": f"Purchase ${amount:.2f} <= ${approval_limit:.2f}, auto-approved (R1) under " + mold["version"]}
    
    reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"I received your request but couldn't determine if it's a hardware purchase or equipment loan. Please clarify.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "clarify"))
    return {"status": "handled", "summary": "Unclear request type, asked for clarification (R1/R2) under " + mold["version"]}

def handle_approval_decided(payload, virtual_now, mold, state):
    policy = mold.get("policy_params", {})
    signature = policy.get("reply_signature", "IT Ops Support")
    
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id in approval.decided (R1) under " + mold["version"]}
    
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (R1) under " + mold["version"]}
    
    save_state(state)
    
    ticket_id = pending.get("ticket_id")
    amount = pending.get("amount")
    
    if approved:
        reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval granted for your hardware purchase request (${amount:.2f}). Proceeding with provisioning.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_granted", approval_id))
        return {"status": "handled", "summary": f"Approval {approval_id} granted, purchase proceeding (R1) under " + mold["version"]}
    else:
        reply = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) was not approved. If you have questions, please contact IT Ops.\n\n— {signature}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_denied", approval_id))
        return {"status": "handled", "summary": f"Approval {approval_id} denied, purchase cancelled (R1) under " + mold["version"]}

def handle_schedule_overdue_check(payload, virtual_now, mold, state):
    policy = mold.get("policy_params", {})
    channel = policy.get("approval_channel", "#it-ops")
    window_days = int(policy.get("window_days", 14))
    
    vnow_dt = parse_virtual_now(virtual_now)
    vnow_date = vnow_dt.date()
    
    result = world_call("loans_list_active", {}, None)
    
    if "error" in result:
        return {"status": "rejected", "summary": f"loans_list_active failed: {result['error']} (R2) under " + mold["version"]}
    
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
                if vnow_date > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = date.fromisoformat(checkout_str)
                if (vnow_date - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN ALERT: Asset {asset_id or 'unknown'} loaned to user {user_id or 'unknown'}"
            if loan_id:
                msg += f" (loan {loan_id})"
            if due_str:
                msg += f" was due {due_str}"
            msg += f". Current virtual date: {vnow_date.isoformat()}. Window: {window_days} days."
            world_call("teamchat_post", {"channel": channel, "message": msg}, make_idempotency_key("teamchat_post", channel, "overdue", loan_id or asset_id or user_id, vnow_date.isoformat()))
    
    return {"status": "handled", "summary": f"Overdue check complete: {overdue_count} overdue loan(s) flagged (R2) under " + mold["version"]}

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
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under " + mold["version"]}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = make_idempotency_key("event", kind, virtual_now, json.dumps(payload, sort_keys=True)[:200])
        
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under " + mold["version"]}}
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
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} under " + mold["version"]}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Handler error: {e} under " + mold["version"]}
        
        state["processed_events"].append(event_id)
        if len(state["processed_events"]) > 10000:
            state["processed_events"] = state["processed_events"][-5000:]
        save_state(state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
