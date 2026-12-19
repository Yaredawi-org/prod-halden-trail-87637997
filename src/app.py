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
    return {
        "processed_events": [],
        "pending_approvals": {},
        "completed_actions": {},
        "monotonic_counter": 0
    }


def save_state(state):
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    if state_path:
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
    combined = subject + " " + body
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", combined)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None


def is_hardware_purchase(payload: dict) -> bool:
    text = (payload.get("subject", "") + " " + (payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or "")).lower()
    keywords = ["purchase", "buy", "order", "procure", "hardware", "equipment", "laptop", "monitor", "desktop", "server", "device", "peripheral"]
    return any(k in text for k in keywords)


def is_loan_request(payload: dict) -> bool:
    text = (payload.get("subject", "") + " " + (payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or "")).lower()
    keywords = ["loan", "borrow", "checkout", "check out", "lend", "equipment loan"]
    return any(k in text for k in keywords)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def next_event_id(state: dict) -> str:
    state["monotonic_counter"] = state.get("monotonic_counter", 0) + 1
    return f"evt-{state['monotonic_counter']}"


def call_world(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = hashlib.sha256(f"{tool_name}{json.dumps(arguments, sort_keys=True)}{idempotency_key or ''}".encode()).hexdigest()[:16]
    msg = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF from world"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "Invalid JSON from world"}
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
    vnow_date = parse_virtual_now(virtual_now)
    
    if is_hardware_purchase(payload):
        if amount is None:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask_amount")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Please provide the purchase amount in USD to proceed.\n\n— {signature}"
            }, ik)
            return {"status": "deferred", "summary": f"Asked for purchase amount (R1) under {mold['version']}"}
        
        if amount > approval_limit:
            summary_text = f"Hardware purchase request: ${amount:.2f} (ticket {ticket_id})"
            ik = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
            result = call_world("teamchat_request_approval", {
                "channel": approval_channel,
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary_text
            }, ik)
            
            if "error" in result or "approval_id" not in result:
                ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed")
                call_world("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Failed to request approval for ${amount:.2f}. Please contact IT Ops.\n\n— {signature}"
                }, ik2)
                return {"status": "rejected", "summary": f"Approval request failed (R1) under {mold['version']}"}
            
            approval_id = result["approval_id"]
            state["pending_approvals"][approval_id] = {
                "type": "hardware_purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "virtual_now": virtual_now
            }
            save_state(state)
            
            ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "approval_pending")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request for ${amount:.2f} requires approval (limit: ${approval_limit:.2f}). Approval requested in {approval_channel} (ID: {approval_id}).\n\n— {signature}"
            }, ik2)
            ik3 = make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer")
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, ik3)
            
            return {"status": "deferred", "summary": f"Approval requested for ${amount:.2f} > ${approval_limit:.2f} (R1) under {mold['version']}"}
        else:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request for ${amount:.2f} is within the auto-approval limit (${approval_limit:.2f}). Proceeding with procurement.\n\n— {signature}"
            }, ik)
            ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
            return {"status": "handled", "summary": f"Auto-approved purchase ${amount:.2f} <= ${approval_limit:.2f} (R1) under {mold['version']}"}
    
    elif is_loan_request(payload):
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id") or payload.get("requester_id")
        if not asset_id or not user_id:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "ask_loan_details")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Please provide asset_id and user_id for the equipment loan.\n\n— {signature}"
            }, ik)
            return {"status": "deferred", "summary": f"Asked for loan details (R2) under {mold['version']}"}
        
        checkout_date = vnow_date.isoformat()
        due_date = (vnow_date + timedelta(days=window_days)).isoformat()
        
        ik = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date, due_date)
        result = call_world("assets_assign_loan", {
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": user_id,
            "checkout_date": checkout_date,
            "due_date": due_date
        }, ik)
        
        if "error" in result:
            ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Failed to assign equipment loan: {result['error']}\n\n— {signature}"
            }, ik2)
            return {"status": "rejected", "summary": f"Loan assignment failed (R2) under {mold['version']}"}
        
        ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "loan_confirmed")
        call_world("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Equipment loan assigned: asset {asset_id} to user {user_id}. Due date: {due_date} ({window_days} days).\n\n— {signature}"
        }, ik2)
        ik3 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik3)
        
        return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under {mold['version']}"}
    
    else:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "unknown_type")
        call_world("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"I can help with hardware purchases or equipment loans. Please clarify your request.\n\n— {signature}"
        }, ik)
        return {"status": "handled", "summary": f"Unknown request type, asked for clarification under {mold['version']}"}


def handle_approval_decided(payload: dict, mold: dict, state: dict) -> dict:
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id under {mold['version']}"}
    
    event_id = payload.get("event_id") or f"approval-{approval_id}-{payload.get('decision', payload.get('approved', 'unknown'))}"
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval event {event_id} under {mold['version']}"}
    
    approved = False
    if "approved" in payload:
        approved = bool(payload["approved"])
    elif "decision" in payload:
        approved = str(payload["decision"]).lower() == "approved"
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        state["processed_events"].append(event_id)
        save_state(state)
        return {"status": "handled", "summary": f"Unknown approval_id {approval_id} under {mold['version']}"}
    
    signature = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    ticket_id = pending.get("ticket_id")
    
    if approved:
        if pending["type"] == "hardware_purchase":
            amount = pending["amount"]
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "approved")
            call_world("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request for ${amount:.2f} has been approved. Proceeding with procurement.\n\n— {signature}"
            }, ik)
            ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
            state["completed_actions"][f"purchase-{ticket_id}"] = {"approved": True, "amount": amount}
        
        state["processed_events"].append(event_id)
        save_state(state)
        return {"status": "handled", "summary": f"Approval {approval_id} executed (R1) under {mold['version']}"}
    else:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "rejected")
        call_world("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request has been declined.\n\n— {signature}"
        }, ik)
        ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
        
        state["processed_events"].append(event_id)
        save_state(state)
        return {"status": "handled", "summary": f"Approval {approval_id} rejected (R1) under {mold['version']}"}


def handle_overdue_check(virtual_now: str, mold: dict, state: dict) -> dict:
    policy = mold.get("policy_params", {})
    window_days = int(policy.get("window_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    vnow_date = parse_virtual_now(virtual_now)
    
    result = call_world("loans_list_active", {}, None)
    
    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items"):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_date_str = loan.get("due_date") or loan.get("dueDate")
        checkout_date_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId")
        user_id = loan.get("user_id") or loan.get("userId")
        loan_id = loan.get("id") or loan.get("loan_id")
        
        is_overdue = False
        if due_date_str:
            try:
                due_date = date.fromisoformat(due_date_str)
                if vnow_date > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_date_str:
            try:
                checkout_date = date.fromisoformat(checkout_date_str)
                if (vnow_date - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN ALERT: Asset {asset_id} loaned to user {user_id}"
            if loan_id:
                msg += f" (loan {loan_id})"
            if due_date_str:
                msg += f" was due {due_date_str}"
            msg += f". Current virtual date: {vnow_date.isoformat()}. Window: {window_days} days."
            
            ik = make_idempotency_key("teamchat_post", approval_channel, str(asset_id), str(user_id), vnow_date.isoformat())
            call_world("teamchat_post", {"channel": approval_channel, "message": msg}, ik)
    
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"}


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
            resp = {
                "id": req_id,
                "result": {"ok": True, "version": mold["version"]}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        event_id = payload.get("event_id") or next_event_id(state)
        if event_id in state["processed_events"]:
            resp = {
                "id": req_id,
                "result": {"status": "handled", "summary": f"Duplicate event {event_id} under {mold['version']}"}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                result = handle_approval_decided(payload, mold, state)
            elif kind == "schedule.overdue_check":
                result = handle_overdue_check(virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind: {kind} under {mold['version']}"}
            
            if result.get("status") in ("handled", "deferred"):
                state["processed_events"].append(event_id)
                save_state(state)
            
            resp = {"id": req_id, "result": result}
        except Exception as e:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Internal error: {e} under {mold['version']}"}}
        
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
