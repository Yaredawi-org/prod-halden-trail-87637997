import sys
import json
import os
import re
import hashlib
import tempfile
from datetime import datetime, date, timedelta
from pathlib import Path


def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    state_path = os.getenv("RUNTIME_STATE_PATH")
    if state_path:
        p = Path(state_path)
        if p.exists():
            try:
                with p.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": [], "monotonic_counter": 0}


def save_state(state):
    state_path = os.getenv("RUNTIME_STATE_PATH")
    if state_path:
        p = Path(state_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=p.parent, delete=False, encoding="utf-8") as tf:
            json.dump(state, tf)
            tf.flush()
            os.fsync(tf.fileno())
            tmp_name = tf.name
        os.replace(tmp_name, p)


def parse_virtual_now(virtual_now: str) -> date:
    if not virtual_now:
        return date.today()
    try:
        dt = datetime.fromisoformat(virtual_now.replace("Z", "+00:00"))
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
    text = " ".join([str(payload.get("subject", "")), str(payload.get("message", ""))])
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    base = "|".join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(base.encode()).hexdigest()[:64]


def make_event_id(payload: dict, virtual_now: str, kind: str) -> str:
    eid = payload.get("event_id")
    if eid:
        return str(eid)
    ticket_id = payload.get("ticket_id", "")
    base = f"{kind}|{ticket_id}|{virtual_now}"
    return hashlib.sha256(base.encode()).hexdigest()[:32]


def call_world(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = f"wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))[:12]}"
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg) + "\n")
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


def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    window_days = int(policy.get("window_days", 14))
    
    ticket_id = payload.get("ticket_id", "")
    subject = payload.get("subject", "")
    message = payload.get("message", "")
    user_id = payload.get("user_id", "")
    asset_id = payload.get("asset_id", "")
    
    amount = extract_amount(payload)
    
    is_purchase = any(kw in (subject + " " + message).lower() for kw in ["purchase", "buy", "order", "procure", "hardware", "equipment", "laptop", "monitor", "dock", "mouse", "keyboard", "headset", "phone", "tablet", "server", "storage", "network", "accessory", "peripheral"])
    is_loan = any(kw in (subject + " " + message).lower() for kw in ["loan", "borrow", "checkout", "lend", "temporary", "short-term", "short term"])
    
    applied_rules = []
    
    if is_purchase:
        applied_rules.append("R1")
        if amount is None:
            reply_msg = f"Please provide the estimated amount (USD) for this hardware purchase request.\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "ask_amount"))
            return {"status": "handled", "summary": f"Asked for purchase amount (R1) under {mold['version']}"}
        
        if amount > approval_limit:
            summary_text = f"Hardware purchase request: {subject} (${amount:.2f})"
            result = call_world("teamchat_request_approval", {"channel": channel, "ticket_id": ticket_id, "amount": amount, "summary": summary_text}, make_idempotency_key("teamchat_request_approval", ticket_id, str(amount)))
            if "error" in result or "approval_id" not in result:
                err = result.get("error", "missing approval_id")
                reply_msg = f"Approval request failed: {err}. Cannot proceed without approval for amounts above ${approval_limit:.2f}.\n\n— {signature}"
                call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                return {"status": "rejected", "summary": f"Approval request failed (R1) under {mold['version']}"}
            
            approval_id = result["approval_id"]
            state["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "subject": subject,
                "user_id": user_id,
                "virtual_now": virtual_now
            }
            reply_msg = f"Your hardware purchase request (${amount:.2f}) requires approval in {channel}. Awaiting decision.\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "awaiting_approval"))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
            return {"status": "deferred", "summary": f"Purchase >${approval_limit:.2f} deferred for approval (R1) under {mold['version']}"}
        else:
            reply_msg = f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning.\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return {"status": "handled", "summary": f"Purchase <=${approval_limit:.2f} auto-approved (R1) under {mold['version']}"}
    
    elif is_loan:
        applied_rules.append("R2")
        if not asset_id or not user_id:
            reply_msg = f"Please provide asset_id and user_id for the equipment loan.\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "ask_loan_details"))
            return {"status": "handled", "summary": f"Asked for loan details (R2) under {mold['version']}"}
        
        checkout_dt = parse_virtual_now(virtual_now)
        due_dt = checkout_dt + timedelta(days=window_days)
        
        result = call_world("assets_assign_loan", {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": checkout_dt.isoformat(), "due_date": due_dt.isoformat()}, make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_dt.isoformat()))
        
        if "error" in result:
            reply_msg = f"Failed to assign loan: {result['error']}\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed"))
            return {"status": "rejected", "summary": f"Loan assignment failed (R2) under {mold['version']}"}
        
        reply_msg = f"Equipment loan assigned: asset {asset_id} to user {user_id}. Due date: {due_dt.isoformat()} ({window_days} days).\n\n— {signature}"
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned"))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under {mold['version']}"}
    
    else:
        reply_msg = f"Thank you for contacting IT Ops. Please clarify if this is a hardware purchase or equipment loan request.\n\n— {signature}"
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "clarify"))
        return {"status": "handled", "summary": f"Clarification requested under {mold['version']}"}


def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    signature = policy.get("reply_signature", "IT Ops Support")
    
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "handled", "summary": f"No approval_id in payload under {mold['version']}"}
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed under {mold['version']}"}
    
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    
    ticket_id = pending.get("ticket_id", "")
    
    if approved:
        if pending["type"] == "purchase":
            amount = pending.get("amount", 0)
            reply_msg = f"Your hardware purchase request (${amount:.2f}) has been approved. Proceeding with provisioning.\n\n— {signature}"
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "approved", approval_id))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return {"status": "handled", "summary": f"Purchase approved and completed (R1) under {mold['version']}"}
    else:
        reply_msg = f"Your hardware purchase request has been declined.\n\n— {signature}"
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": reply_msg}, make_idempotency_key("helpdesk_reply", ticket_id, "declined", approval_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Purchase declined (R1) under {mold['version']}"}


def handle_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    channel = policy.get("approval_channel", "#it-ops")
    window_days = int(policy.get("window_days", 14))
    
    vdate = parse_virtual_now(virtual_now)
    
    result = call_world("loans_list_active", {}, None)
    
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
        asset_id = loan.get("asset_id", "unknown")
        user_id = loan.get("user_id", "unknown")
        loan_id = loan.get("id", loan.get("loan_id", "unknown"))
        
        is_overdue = False
        if due_str:
            try:
                due_date = date.fromisoformat(due_str[:10])
                if vdate > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = date.fromisoformat(checkout_str[:10])
                if (vdate - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN: Loan {loan_id} (asset {asset_id}, user {user_id}) is overdue as of {vdate.isoformat()}."
            call_world("teamchat_post", {"channel": channel, "message": msg}, make_idempotency_key("teamchat_post", channel, loan_id, vdate.isoformat()))
    
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans flagged (R2) under {mold['version']}"}


def main():
    mold = load_mold()
    state = load_state()
    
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
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        event_id = make_event_id(payload, virtual_now, kind)
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                result = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} under {mold['version']}"}
            
            state["processed_events"].append(event_id)
            if len(state["processed_events"]) > 10000:
                state["processed_events"] = state["processed_events"][-5000:]
            save_state(state)
            
            resp = {"id": req_id, "result": result}
        except Exception as e:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Error handling {kind}: {e} under {mold['version']}"}}
        
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
