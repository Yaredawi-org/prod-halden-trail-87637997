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

def extract_amount(text: str):
    if not text:
        return None
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except Exception:
            return None
    return None
def is_purchase_request(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    purchase_kw = ["purchase", "buy", "order", "procure", "acquire", "request", "need", "want"]
    hardware_kw = ["hardware", "laptop", "monitor", "dock", "keyboard", "mouse", "headset", "webcam", "equipment", "device", "computer", "macbook", "thinkpad", "desktop", "workstation", "peripheral", "accessory"]
    return any(p in t for p in purchase_kw) and any(h in t for h in hardware_kw)
def is_loan_request(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    loan_kw = ["loan", "borrow", "checkout", "check out", "lend", "temporary", "short-term", "short term"]
    hardware_kw = ["hardware", "laptop", "monitor", "dock", "keyboard", "mouse", "headset", "webcam", "equipment", "device", "computer", "macbook", "thinkpad", "desktop", "workstation", "peripheral", "accessory"]
    return any(l in t for l in loan_kw) and any(h in t for h in hardware_kw)
def make_idempotency_key(tool_name: str, *parts) -> str:
    s = tool_name + "|" + "|".join(str(p) for p in parts)
    return hashlib.sha256(s.encode()).hexdigest()[:32]
def make_event_id(payload: dict, kind: str, virtual_now: str) -> str:
    eid = payload.get("event_id")
    if eid:
        return str(eid)
    base = f"{kind}|{virtual_now}|{json.dumps(payload, sort_keys=True, separators=(',', ':'))}"
    return hashlib.sha256(base.encode()).hexdigest()[:32]

def call_world(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = make_idempotency_key("call", tool_name, json.dumps(arguments, sort_keys=True))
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

def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict):
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    subject = payload.get("subject", "") or ""
    message = payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or ""
    combined_text = f"{subject} {message}".strip()
    amount = payload.get("amount") or payload.get("amount_usd")
    if amount is None:
        amount = extract_amount(combined_text)
    asset_id = payload.get("asset_id")
    user_id = payload.get("user_id") or payload.get("requester_id")
    approval_limit = mold.get("policy_params", {}).get("approval_limit_usd", 300.0)
    approval_channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    window_days = mold.get("policy_params", {}).get("window_days", 14)
    reply_sig = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    vdate = parse_virtual_now(virtual_now)
    # Structured non-threshold loan request (asset_id + user_id, no amount)
    if asset_id and user_id and amount is None:
        due_date = (vdate + timedelta(days=window_days)).isoformat()
        checkout_date = vdate.isoformat()
        ik = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date, due_date)
        res = call_world("assets_assign_loan", {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": checkout_date, "due_date": due_date}, ik)
        if "error" in res:
            return {"status": "rejected", "summary": f"Loan assignment failed: {res['error']} (R2) under {mold['version']}"}
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Equipment loan assigned. Asset {asset_id} checked out to {user_id}. Due back by {due_date}.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned", asset_id, user_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Equipment loan assigned for asset {asset_id} to {user_id} due {due_date} (R2) under {mold['version']}"}
    # Purchase request with amount
    if is_purchase_request(combined_text) and amount is not None:
        if amount > approval_limit:
            summary = f"Hardware purchase request: ${amount:.2f} (above ${approval_limit:.2f} limit)"
            ik = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}", virtual_now)
            res = call_world("teamchat_request_approval", {"channel": approval_channel, "ticket_id": ticket_id, "amount": amount, "summary": summary}, ik)
            if "error" in res or "approval_id" not in res:
                err = res.get('error', 'no approval_id returned')
                call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval request failed: {err}.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                return {"status": "rejected", "summary": f"Approval request failed: {err} (R1) under {mold['version']}"}
            approval_id = res["approval_id"]
            state["pending_approvals"][approval_id] = {"ticket_id": ticket_id, "amount": amount, "action": "provision_purchase", "virtual_now": virtual_now}
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) requires approval. A request has been sent to {approval_channel}.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approval_requested", approval_id))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
            return {"status": "deferred", "summary": f"Purchase approval requested for ${amount:.2f} (approval_id={approval_id}) (R1) under {mold['version']}"}
        else:
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved", f"{amount:.2f}"))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return {"status": "handled", "summary": f"Purchase auto-approved ${amount:.2f} <= ${approval_limit:.2f} (R1) under {mold['version']}"}
    # Loan request via keywords (no structured asset_id/user_id)
    if is_loan_request(combined_text):
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"To process an equipment loan, please provide the asset ID and your user ID.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "loan_info_requested"))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
        return {"status": "handled", "summary": "Loan request received; asked for asset_id and user_id (R2) under " + mold["version"]}
    # Fallback
    call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Thanks for contacting IT Ops. Could you clarify if this is a hardware purchase (include estimated cost) or an equipment loan (provide asset ID)?\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "clarification_requested"))
    call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
    return {"status": "handled", "summary": "Clarification requested (R1/R2) under " + mold["version"]}

def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict):
    approval_id = payload.get("approval_id")
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id"}
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = (decision == "approved")
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed (R1) under {mold['version']}"}
    ticket_id = pending.get("ticket_id")
    amount = pending.get("amount")
    action = pending.get("action")
    reply_sig = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    approval_channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    if approved and action == "provision_purchase":
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) has been approved. Provisioning will begin.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "approved", approval_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Purchase approved and provisioned for ${amount:.2f} (approval_id={approval_id}) (R1) under {mold['version']}"}
    else:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) was not approved.\n\n— {reply_sig}"}, make_idempotency_key("helpdesk_reply", ticket_id, "rejected", approval_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Purchase rejected for ${amount:.2f} (approval_id={approval_id}) (R1) under {mold['version']}"}

def handle_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict):
    vdate = parse_virtual_now(virtual_now)
    window_days = mold.get("policy_params", {}).get("window_days", 14)
    approval_channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    res = call_world("loans_list_active", {}, None)
    if "error" in res:
        return {"status": "rejected", "summary": f"Failed to list active loans: {res['error']} (R2) under {mold['version']}"}
    loans = res.get("loans") or res.get("records") or res.get("items") or []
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
            msg = f"OVERDUE LOAN ALERT: Asset {asset_id} loaned to {user_id} is overdue (due: {due_str or 'unknown'}, checked out: {checkout_str or 'unknown'}). Loan ID: {loan_id or 'unknown'}"
            call_world("teamchat_post", {"channel": approval_channel, "message": msg}, make_idempotency_key("teamchat_post", "overdue", loan_id or asset_id or user_id, virtual_now))
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"}

def main():
    mold = load_mold()
    state = load_state(mold)
    version = mold.get("version", "v1")
    while True:
        line = sys.stdin.readline()
        if not line:
            break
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
            sys.stdout.write(json.dumps({"id": req_id, "result": {"ok": True, "version": version}}, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            sys.stdout.write(json.dumps({"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        event_id = make_event_id(payload, kind, virtual_now)
        if event_id in state["processed_events"]:
            sys.stdout.write(json.dumps({"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored"}}, separators=(',', ':')) + "\n")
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
                result = {"status": "rejected", "summary": f"Unknown event kind {kind}"}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Handler error: {e}"}
        state["processed_events"].append(event_id)
        if len(state["processed_events"]) > 10000:
            state["processed_events"] = state["processed_events"][-5000:]
        save_state(state)
        sys.stdout.write(json.dumps({"id": req_id, "result": result}, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
