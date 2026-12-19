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
POLICY = MOLD["policy_params"]
WINDOW_DAYS = int(POLICY.get("window_days", 14))
APPROVAL_LIMIT = float(POLICY.get("approval_limit_usd", 300.0))
APPROVAL_CHANNEL = POLICY.get("approval_channel", "#it-ops")
REPLY_SIGNATURE = POLICY.get("reply_signature", "IT Ops Support")

STATE_PATH = os.environ.get("RUNTIME_STATE_PATH")

def load_state():
    if STATE_PATH and os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {
                    "processed_events": set(data.get("processed_events", [])),
                    "pending_approvals": data.get("pending_approvals", {}),
                    "completed_actions": set(data.get("completed_actions", [])),
                }
        except Exception:
            pass
    return {"processed_events": set(), "pending_approvals": {}, "completed_actions": set()}

def save_state(state):
    if not STATE_PATH:
        return
    tmp = STATE_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "processed_events": list(state["processed_events"]),
                "pending_approvals": state["pending_approvals"],
                "completed_actions": list(state["completed_actions"]),
            }, f)
        os.replace(tmp, STATE_PATH)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass

STATE = load_state()

MONOTONIC = 0
def next_monotonic():
    global MONOTONIC
    MONOTONIC += 1
    return MONOTONIC

def make_idempotency_key(tool_name, *parts):
    base = tool_name + "|" + "|".join(str(p) for p in parts)
    return hashlib.sha256(base.encode()).hexdigest()[:32]

def parse_virtual_now(vnow_str):
    if not vnow_str:
        return datetime.datetime.now(datetime.timezone.utc)
    s = vnow_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc)

def extract_amount(payload):
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    text = " ".join(str(payload.get(k, "")) for k in ("subject", "message", "description", "body"))
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except Exception:
            pass
    return None

def is_purchase_request(payload):
    text = " ".join(str(payload.get(k, "")).lower() for k in ("subject", "message", "description", "body", "type", "category"))
    purchase_kw = ["purchase", "buy", "order", "procure", "acquire", "hardware", "equipment", "laptop", "monitor", "dock", "keyboard", "mouse", "headset", "phone", "tablet", "printer", "server", "storage", "network", "accessory", "peripheral"]
    return any(kw in text for kw in purchase_kw)

def is_loan_request(payload):
    text = " ".join(str(payload.get(k, "")).lower() for k in ("subject", "message", "description", "body", "type", "category"))
    loan_kw = ["loan", "borrow", "checkout", "check out", "lend", "temporary", "short-term", "short term", "equipment loan", "asset loan"]
    return any(kw in text for kw in loan_kw)

def world_call(tool_name, arguments, idempotency_key):
    req_id = f"wc-{next_monotonic()}"
    msg = {"id": req_id, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg) + "\n")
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

def handle_ticket_created(req_id, virtual_now, payload):
    event_id = payload.get("event_id") or make_idempotency_key("event", virtual_now, json.dumps(payload, sort_keys=True))
    if event_id in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate event {event_id} ignored (R1,R2) under {VERSION}"}
    ticket_id = payload.get("ticket_id") or payload.get("id")
    if not ticket_id:
        return {"status": "rejected", "summary": f"Missing ticket_id (R1,R2) under {VERSION}"}
    amount = extract_amount(payload)
    vnow_dt = parse_virtual_now(virtual_now)
    vnow_date = vnow_dt.date()
    due_date = (vnow_dt + datetime.timedelta(days=WINDOW_DAYS)).date().isoformat()
    checkout_date = vnow_date.isoformat()
    user_id = payload.get("user_id") or payload.get("requester_id") or "unknown"
    asset_id = payload.get("asset_id") or "unspecified"
    if is_purchase_request(payload):
        if amount is None:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "amount_missing")
            world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Please provide the purchase amount for this request. {REPLY_SIGNATURE}"}, ik)
            STATE["processed_events"].add(event_id)
            save_state(STATE)
            return {"status": "handled", "summary": f"Asked for missing amount on purchase request {ticket_id} (R1) under {VERSION}"}
        if amount > APPROVAL_LIMIT:
            summary = f"Hardware purchase request ${amount:.2f} exceeds ${APPROVAL_LIMIT:.2f} limit; approval required in {APPROVAL_CHANNEL}"
            ik = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
            result = world_call("teamchat_request_approval", {"channel": APPROVAL_CHANNEL, "ticket_id": ticket_id, "amount": amount, "summary": summary}, ik)
            if "error" in result or "approval_id" not in result:
                err = result.get("error", "no approval_id")
                ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed")
                world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval request failed: {err}. {REPLY_SIGNATURE}"}, ik2)
                STATE["processed_events"].add(event_id)
                save_state(STATE)
                return {"status": "rejected", "summary": f"Approval request failed for {ticket_id}: {err} (R1) under {VERSION}"}
            approval_id = result["approval_id"]
            STATE["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "event_id": event_id,
            }
            ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "approval_pending")
            world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your purchase request (${amount:.2f}) requires approval. A request has been sent to {APPROVAL_CHANNEL}. {REPLY_SIGNATURE}"}, ik2)
            ik3 = make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer")
            world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"}, ik3)
            STATE["processed_events"].add(event_id)
            save_state(STATE)
            return {"status": "deferred", "summary": f"Purchase approval requested for {ticket_id} (${amount:.2f}) via {approval_id} (R1) under {VERSION}"}
        else:
            ik = make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved")
            world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your purchase request (${amount:.2f}) is within the auto-approval limit (${APPROVAL_LIMIT:.2f}). Proceeding with provisioning. {REPLY_SIGNATURE}"}, ik)
            ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
            world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
            STATE["processed_events"].add(event_id)
            save_state(STATE)
            return {"status": "handled", "summary": f"Auto-approved purchase {ticket_id} (${amount:.2f} <= ${APPROVAL_LIMIT:.2f}) (R1) under {VERSION}"}
    elif is_loan_request(payload):
        ik = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date, due_date)
        result = world_call("assets_assign_loan", {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": checkout_date, "due_date": due_date}, ik)
        if "error" in result:
            err = result["error"]
            ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed")
            world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Failed to assign loan: {err}. {REPLY_SIGNATURE}"}, ik2)
            STATE["processed_events"].add(event_id)
            save_state(STATE)
            return {"status": "rejected", "summary": f"Loan assignment failed for {ticket_id}: {err} (R2) under {VERSION}"}
        ik2 = make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Equipment loan assigned: asset {asset_id} checked out on {checkout_date}, due back by {due_date} ({WINDOW_DAYS} days). {REPLY_SIGNATURE}"}, ik2)
        ik3 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
        world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik3)
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Equipment loan assigned for {ticket_id}: asset {asset_id} due {due_date} (R2) under {VERSION}"}
    else:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "unrecognized")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Request type not recognized as purchase or loan. Please clarify. {REPLY_SIGNATURE}"}, ik)
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Unrecognized request type for {ticket_id} (R1,R2) under {VERSION}"}

def handle_approval_decided(req_id, virtual_now, payload):
    approval_id = payload.get("approval_id") or payload.get("id")
    event_id = payload.get("event_id") or make_idempotency_key("approval_event", approval_id, json.dumps(payload, sort_keys=True))
    if event_id in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval event {event_id} ignored (R1) under {VERSION}"}
    if not approval_id or approval_id not in STATE["pending_approvals"]:
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Unknown or already processed approval_id {approval_id} (R1) under {VERSION}"}
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    pending = STATE["pending_approvals"].pop(approval_id)
    ticket_id = pending.get("ticket_id")
    amount = pending.get("amount")
    if approved:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "approved")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your purchase request (${amount:.2f}) has been approved. Proceeding with provisioning. {REPLY_SIGNATURE}"}, ik)
        ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
        world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Purchase approved and provisioned for {ticket_id} (${amount:.2f}) via {approval_id} (R1) under {VERSION}"}
    else:
        ik = make_idempotency_key("helpdesk_reply", ticket_id, "rejected")
        world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your purchase request (${amount:.2f}) was not approved. {REPLY_SIGNATURE}"}, ik)
        ik2 = make_idempotency_key("helpdesk_set_status", ticket_id, "solved")
        world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"}, ik2)
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Purchase rejected for {ticket_id} (${amount:.2f}) via {approval_id} (R1) under {VERSION}"}

def handle_overdue_check(req_id, virtual_now, payload):
    event_id = payload.get("event_id") or make_idempotency_key("overdue_check", virtual_now)
    if event_id in STATE["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate overdue check {event_id} ignored (R2) under {VERSION}"}
    vnow_dt = parse_virtual_now(virtual_now)
    vnow_date = vnow_dt.date()
    result = world_call("loans_list_active", {}, None)
    if "error" in result:
        STATE["processed_events"].add(event_id)
        save_state(STATE)
        return {"status": "handled", "summary": f"Overdue check failed to list loans: {result['error']} (R2) under {VERSION}"}
    loans = result.get("loans") or result.get("records") or result.get("items") or []
    overdue_count = 0
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId") or "unknown"
        user_id = loan.get("user_id") or loan.get("userId") or "unknown"
        loan_id = loan.get("id") or loan.get("loan_id") or "unknown"
        is_overdue = False
        if due_str:
            try:
                due_date = datetime.date.fromisoformat(due_str[:10])
                if vnow_date > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = datetime.date.fromisoformat(checkout_str[:10])
                if (vnow_date - checkout_date).days > WINDOW_DAYS:
                    is_overdue = True
            except Exception:
                pass
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN: asset {asset_id} (loan {loan_id}) checked out to user {user_id} on {checkout_str or 'unknown'}, due {due_str or 'unknown'} — {WINDOW_DAYS}-day window exceeded as of {vnow_date.isoformat()}"
            ik = make_idempotency_key("teamchat_post", APPROVAL_CHANNEL, loan_id, vnow_date.isoformat())
            world_call("teamchat_post", {"channel": APPROVAL_CHANNEL, "message": msg}, ik)
    STATE["processed_events"].add(event_id)
    save_state(STATE)
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loan(s) flagged in {APPROVAL_CHANNEL} (R2) under {VERSION}"}

def main():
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
            resp = {"id": req_id, "result": {"ok": True, "version": VERSION}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            resp = {"id": req_id, "error": f"Unknown method {method}"}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(req_id, virtual_now, payload)
            elif kind == "approval.decided":
                result = handle_approval_decided(req_id, virtual_now, payload)
            elif kind == "schedule.overdue_check":
                result = handle_overdue_check(req_id, virtual_now, payload)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} under {VERSION}"}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Internal error handling {kind}: {e} under {VERSION}"}
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
